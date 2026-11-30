"""
Joulescope JS220 硬件控制与数据采集模块。
支持：
1. 自动扫描并识别连接的 Joulescope 设备型号 (JS220/JS110) 与设备序列号 (SN)。
2. 配置采样模式 (stream 连续高速流模式 / statistics 硬件统计模式)、采样率、电流量程与电压量程。
3. 采集阶段时序数据 (电流 mA、电压 V、功率 mW) 并支持实时波形回调与 GPI 电平读取。
4. 内置高仿真度 MockJS220 设备驱动，在未连接实体仪器时也可完整演练与验证自动化测试流程。
5. 兼容安装 numpy 环境与零 numpy 的纯 Python 环境开箱即用。
"""

from __future__ import annotations

import logging
import math
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .models import DeviceInfo, SamplingConfig

logger = logging.getLogger(__name__)

try:
    import numpy as np

    HAS_NUMPY = True
except ImportError:
    np = None
    HAS_NUMPY = False

try:
    import joulescope

    HAS_JOULESCOPE_LIB = True
except ImportError:
    joulescope = None
    HAS_JOULESCOPE_LIB = False


@dataclass
class SampleChunk:
    """一段采样时序数据块（已统一转换为 mA, V, mW）。"""

    timestamps_s: Sequence[float]  # 绝对时间戳 (Unix epoch seconds)
    current_mA: Sequence[float]    # 电流 (mA)
    voltage_V: Sequence[float]     # 电压 (V)
    power_mW: Sequence[float]      # 功率 (mW)
    gpi0: int = 0                  # GPI0 电平状态 (0 或 1)
    # 若硬件/高速块内已统计出极值，可保留用于高精度极值合并
    raw_max_current_mA: Optional[float] = None
    raw_min_current_mA: Optional[float] = None
    raw_sample_count: int = 0


# 通用示例串口指令及仿真参考电流 (mA)，仅用于离线 Mock 演示与下拉快捷输入
DEMO_CMD_REFERENCE_MA: Dict[str, float] = {
    "power_mode idle": 30.0,
    "power_mode active": 65.0,
    "power_mode wifi_tx": 120.0,
    "power_mode light_sleep": 0.85,
    "power_mode deep_sleep": 0.02,
}


class JS220Controller:
    """Joulescope JS220 控制器，统一管理实体 JS220 与虚拟仿真设备。"""

    SUPPORTED_STREAM_RATES = [
        2_000_000,
        1_000_000,
        500_000,
        200_000,
        100_000,
        50_000,
        20_000,
        10_000,
        5_000,
        2_000,
        1_000,
    ]
    SUPPORTED_CURRENT_RANGES = [
        "auto",
        "10 A",
        "2 A",
        "180 mA",
        "18 mA",
        "1.8 mA",
        "180 µA",
        "18 µA",
        "off",
    ]
    SUPPORTED_VOLTAGE_RANGES = ["15 V", "5 V"]

    def __init__(self, use_mock: bool = False) -> None:
        self._use_mock = use_mock
        self._device = None
        self._device_info: Optional[DeviceInfo] = None
        self._sampling_config = SamplingConfig()
        self._is_open = False
        self._lock = threading.Lock()

        # 仿真模式状态参数
        self._mock_target_current_mA: float = 35.0
        self._mock_supply_voltage_V: float = 3.30
        self._mock_firmware_factor: float = 1.0
        self._mock_gpi0_level: int = 0
        self._latest_gpi0_level: int = 0

    @staticmethod
    def scan_devices(include_mock: bool = False) -> List[DeviceInfo]:
        """扫描当前 Windows 主机上连接的所有 Joulescope 设备并返回型号与序列号信息。"""
        found: List[DeviceInfo] = []
        driver_ver = getattr(joulescope, "__version__", "unknown") if HAS_JOULESCOPE_LIB else "not_installed"

        if HAS_JOULESCOPE_LIB:
            try:
                devices = joulescope.scan()
                for dev in devices:
                    name_str = str(dev)
                    model = getattr(dev, "model", None) or "JS220"
                    serial_num = getattr(dev, "device_serial_number", None)
                    if not serial_num:
                        m = re.search(r"(JS\d+)[-_:]?(\w+)", name_str, re.IGNORECASE)
                        if m:
                            model = m.group(1).upper()
                            serial_num = m.group(2)
                        else:
                            serial_num = name_str

                    dev_path = getattr(dev, "device_path", name_str)
                    info = DeviceInfo(
                        model=str(model).upper(),
                        serial_number=str(serial_num),
                        device_path=str(dev_path),
                        hardware_version="Rev.A",
                        firmware_version="1.3.0",
                        driver_version=driver_ver,
                        is_mock=False,
                    )
                    found.append(info)
            except Exception as exc:
                logger.warning("扫描 Joulescope 硬件异常: %s", exc)

        if include_mock:
            found.append(
                DeviceInfo(
                    model="JS220",
                    serial_number="MOCK-JS220-001888",
                    device_path="mock://js220/001888",
                    hardware_version="JS220-Sim-1.0",
                    firmware_version="1.3.0-sim",
                    driver_version=driver_ver,
                    is_mock=True,
                )
            )
        return found

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def device_info(self) -> Optional[DeviceInfo]:
        return self._device_info

    def set_mock_hint(
        self,
        expected_mA: Optional[float] = None,
        uart_cmd: str = "",
        firmware_version: str = "",
    ) -> None:
        """在模拟模式下，根据当前阶段的预期电流或串口指令自动调整仿真电流。"""
        cmd_clean = " ".join((uart_cmd or "").strip().split())
        if expected_mA is not None and expected_mA > 0:
            base = float(expected_mA)
        elif cmd_clean in DEMO_CMD_REFERENCE_MA:
            base = DEMO_CMD_REFERENCE_MA[cmd_clean]
        elif "deep" in cmd_clean.lower():
            base = 0.02
        elif "light" in cmd_clean.lower():
            base = 0.85
        elif "wifi" in cmd_clean.lower() or "tx" in cmd_clean.lower():
            base = 120.0
        elif "active" in cmd_clean.lower() or "busy" in cmd_clean.lower():
            base = 65.0
        else:
            base = 30.0

        # 不同固件版本在模拟模式下产生可复现的细微差异，方便直接演示多固件版本对比
        fw_factor = 1.0
        if firmware_version:
            fw_low = firmware_version.lower()
            if "v2" in fw_low or "opt" in fw_low or "low" in fw_low:
                fw_factor = 0.945  # 优化版固件功耗降低约 5.5%
            elif "v3" in fw_low or "debug" in fw_low:
                fw_factor = 1.042
            elif "v1" in fw_low or "base" in fw_low:
                fw_factor = 1.0

        self._mock_target_current_mA = base * fw_factor
        self._mock_firmware_factor = fw_factor

    def set_mock_gpi0(self, level: int) -> None:
        self._mock_gpi0_level = 1 if level else 0
        self._latest_gpi0_level = self._mock_gpi0_level

    def get_gpi0_level(self) -> int:
        """获取当前 JS220 GPI0 电平状态。"""
        if self._use_mock or (self._device_info and self._device_info.is_mock):
            return self._mock_gpi0_level
        return self._latest_gpi0_level

    def open(self, serial_filter: str = "", allow_mock_fallback: bool = False) -> DeviceInfo:
        """打开连接的 Joulescope 设备并读取详细的型号、序列号及固件版本。"""
        with self._lock:
            if self._is_open and self._device_info is not None:
                return self._device_info

            if self._use_mock:
                self._device_info = DeviceInfo(
                    model="JS220",
                    serial_number=serial_filter or "MOCK-JS220-001888",
                    device_path="mock://js220/001888",
                    hardware_version="JS220-Sim-1.0",
                    firmware_version="1.3.0-sim",
                    driver_version=getattr(joulescope, "__version__", "sim") if HAS_JOULESCOPE_LIB else "sim",
                    is_mock=True,
                )
                self._is_open = True
                logger.info("已启用模拟 Joulescope 设备: %s", self._device_info.display_name)
                return self._device_info

            if not HAS_JOULESCOPE_LIB:
                if allow_mock_fallback:
                    self._use_mock = True
                    return self.open(serial_filter=serial_filter, allow_mock_fallback=False)
                raise RuntimeError(
                    "未检测到 joulescope Python 库，请先运行 pip install -r requirements.txt 安装依赖，"
                    "或启用模拟设备模式 (--mock)。"
                )

            devices = joulescope.scan()
            selected = None
            for dev in devices:
                sn = str(getattr(dev, "device_serial_number", "") or dev)
                if not serial_filter or serial_filter.lower() in sn.lower():
                    selected = dev
                    break

            if selected is None:
                if allow_mock_fallback:
                    logger.warning("未检测到实体 JS220，自动切换到模拟设备模式。")
                    self._use_mock = True
                    return self.open(serial_filter=serial_filter, allow_mock_fallback=False)
                raise RuntimeError(
                    "未检测到已连接的 Joulescope JS220 设备。请检查 USB 连接，或在配置/界面中勾选“模拟设备模式”。"
                )

            selected.open()
            self._device = selected

            model = str(getattr(selected, "model", "JS220")).upper()
            serial_num = str(getattr(selected, "device_serial_number", "") or selected)
            hw_ver = "1.0"
            fw_ver = "1.0"
            try:
                info_dict = selected.info() if callable(getattr(selected, "info", None)) else {}
                if isinstance(info_dict, dict):
                    ctl = info_dict.get("ctl", {})
                    hw_ver = str(ctl.get("hw", {}).get("rev", hw_ver))
                    fw_ver = str(ctl.get("fw", {}).get("ver", fw_ver))
            except Exception:
                pass

            self._device_info = DeviceInfo(
                model=model,
                serial_number=serial_num,
                device_path=str(getattr(selected, "device_path", str(selected))),
                hardware_version=hw_ver,
                firmware_version=fw_ver,
                driver_version=getattr(joulescope, "__version__", "unknown"),
                is_mock=False,
            )
            self._is_open = True
            logger.info("成功连接实体 Joulescope: %s", self._device_info.display_name)
            return self._device_info

    def configure(self, config: SamplingConfig) -> None:
        """应用采样模式、采样频率、电流量程与电压量程设置。"""
        self._sampling_config = config
        if not self._is_open:
            return
        if self._use_mock or (self._device_info and self._device_info.is_mock):
            logger.info(
                "[模拟设备] 配置采样参数: mode=%s, sample_rate=%d Hz, downsample=%d Hz, i_range=%s, v_range=%s",
                config.mode,
                config.sample_rate,
                config.downsample_hz,
                config.current_range,
                config.voltage_range,
            )
            return

        dev = self._device
        if dev is None:
            return

        self._safe_param_set(dev, "sensor_power", "on" if config.sensor_power_on else "off")
        self._safe_param_set(dev, "i_range", config.current_range)
        # JS220 底层驱动参数选项为 "15V" / "5V"（无空格），兼容带空格配置
        v_range_norm = str(config.voltage_range or "15V").replace(" ", "")
        self._safe_param_set(dev, "v_range", v_range_norm)
        self._safe_param_set(dev, "sampling_frequency", int(config.sample_rate))

        if config.mode == "statistics":
            self._safe_param_set(dev, "reduction_frequency", f"{int(config.stats_rate_hz)} Hz")

    def get_jls_sample_rate(self) -> int:
        """返回当前配置与硬件状态下写入 .jls 波形文件的实际采样频率 (Hz)。"""
        cfg = self._sampling_config
        if cfg.mode == "statistics":
            return max(1, int(round(cfg.stats_rate_hz)))
        if self._use_mock or (self._device_info and self._device_info.is_mock):
            return max(10, min(int(cfg.downsample_hz), int(cfg.sample_rate)))
        dev = self._device
        if dev is not None:
            hw_fs = int(
                getattr(dev, "output_sampling_frequency", 0)
                or getattr(dev, "sampling_frequency", 0)
                or cfg.sample_rate
            )
            return max(1000, hw_fs)
        return max(1000, int(cfg.sample_rate))

    @staticmethod
    def _safe_param_set(dev, param_name: str, value) -> None:
        try:
            dev.parameter_set(param_name, value)
        except Exception as exc:
            logger.debug("参数 %s=%s 设置跳过: %s", param_name, value, exc)

    def capture_stage(
        self,
        duration_s: float,
        stop_condition: Optional[Callable[[], bool]] = None,
        chunk_callback: Optional[Callable[[SampleChunk], None]] = None,
        abort_event: Optional[threading.Event] = None,
        raw_si_callback: Optional[
            Callable[[Sequence[float], Sequence[float], Optional[Sequence[float]]], None]
        ] = None,
    ) -> SampleChunk:
        """执行单个测试阶段的采样。"""
        if not self._is_open:
            raise RuntimeError("Joulescope 设备尚未打开。")

        if self._use_mock or (self._device_info and self._device_info.is_mock):
            return self._capture_mock(
                duration_s=duration_s,
                stop_condition=stop_condition,
                chunk_callback=chunk_callback,
                abort_event=abort_event,
                raw_si_callback=raw_si_callback,
            )

        if self._sampling_config.mode == "statistics":
            return self._capture_hardware_statistics(
                duration_s=duration_s,
                stop_condition=stop_condition,
                chunk_callback=chunk_callback,
                abort_event=abort_event,
                raw_si_callback=raw_si_callback,
            )
        else:
            return self._capture_hardware_stream(
                duration_s=duration_s,
                stop_condition=stop_condition,
                chunk_callback=chunk_callback,
                abort_event=abort_event,
                raw_si_callback=raw_si_callback,
            )

    def _capture_mock(
        self,
        duration_s: float,
        stop_condition: Optional[Callable[[], bool]],
        chunk_callback: Optional[Callable[[SampleChunk], None]],
        abort_event: Optional[threading.Event],
        raw_si_callback: Optional[
            Callable[[Sequence[float], Sequence[float], Optional[Sequence[float]]], None]
        ] = None,
    ) -> SampleChunk:
        """生成逼真的 ESP32 电流/电压采样流，兼容标准库与 numpy。"""
        cfg = self._sampling_config
        effective_hz = (
            max(1, int(cfg.stats_rate_hz))
            if cfg.mode == "statistics"
            else max(10, min(int(cfg.downsample_hz), int(cfg.sample_rate)))
        )
        slice_s = 0.1  # 每 100ms 产生一个数据块

        all_ts: List[float] = []
        all_i: List[float] = []
        all_v: List[float] = []
        all_p: List[float] = []
        raw_max = -float("inf")
        raw_min = float("inf")
        total_raw_samples = 0

        start_monotonic = time.monotonic()
        start_wall = time.time()
        base_mA = self._mock_target_current_mA
        supply_V = self._mock_supply_voltage_V
        noise_std = max(0.02, base_mA * 0.008)

        while True:
            if abort_event and abort_event.is_set():
                break
            elapsed = time.monotonic() - start_monotonic
            if elapsed >= duration_s:
                break
            if stop_condition and elapsed > 0.05 and stop_condition():
                break

            remain = duration_s - elapsed
            step_s = min(slice_s, max(0.01, remain))
            n_pts = max(1, int(round(effective_hz * step_s)))

            t0 = start_wall + elapsed
            dt = step_s / n_pts
            ts_list: List[float] = []
            cur_list: List[float] = []
            volt_list: List[float] = []
            pwr_list: List[float] = []

            spike_idx = random.randint(0, n_pts - 1) if (n_pts >= 5 and random.random() < 0.25) else -1

            for idx in range(n_pts):
                t_val = t0 + idx * dt
                rel_t = t_val - start_wall
                ripple = (base_mA * 0.005) * math.sin(2.0 * math.pi * 10.0 * rel_t)
                c_val = max(0.001, base_mA + ripple + random.gauss(0.0, noise_std))
                if idx == spike_idx:
                    c_val += base_mA * 0.12
                v_val = supply_V - (c_val / 1000.0) * 0.04 + random.gauss(0.0, 0.0015)
                p_val = c_val * v_val

                ts_list.append(t_val)
                cur_list.append(c_val)
                volt_list.append(v_val)
                pwr_list.append(p_val)

            slice_max = max(cur_list) * 1.015
            slice_min = min(cur_list) * 0.990
            raw_max = max(raw_max, slice_max)
            raw_min = min(raw_min, slice_min)
            raw_cnt = int(round(cfg.sample_rate * step_s))
            total_raw_samples += raw_cnt

            chunk = SampleChunk(
                timestamps_s=ts_list,
                current_mA=cur_list,
                voltage_V=volt_list,
                power_mW=pwr_list,
                gpi0=self._mock_gpi0_level,
                raw_max_current_mA=slice_max,
                raw_min_current_mA=slice_min,
                raw_sample_count=raw_cnt,
            )
            all_ts.extend(ts_list)
            all_i.extend(cur_list)
            all_v.extend(volt_list)
            all_p.extend(pwr_list)

            if raw_si_callback and cur_list:
                try:
                    raw_si_callback(
                        [c / 1000.0 for c in cur_list],
                        volt_list,
                        [p / 1000.0 for p in pwr_list],
                    )
                except Exception as exc:
                    logger.debug("raw_si_callback (mock) 异常: %s", exc)

            if chunk_callback:
                try:
                    chunk_callback(chunk)
                except Exception as exc:
                    logger.debug("chunk_callback 异常: %s", exc)

            target_next = start_monotonic + elapsed + step_s
            sleep_dur = target_next - time.monotonic()
            if sleep_dur > 0:
                time.sleep(sleep_dur)

        if not all_ts:
            now = time.time()
            return SampleChunk(
                timestamps_s=[now],
                current_mA=[base_mA],
                voltage_V=[supply_V],
                power_mW=[base_mA * supply_V],
                gpi0=self._mock_gpi0_level,
                raw_max_current_mA=base_mA,
                raw_min_current_mA=base_mA,
                raw_sample_count=1,
            )

        return SampleChunk(
            timestamps_s=all_ts,
            current_mA=all_i,
            voltage_V=all_v,
            power_mW=all_p,
            gpi0=self._mock_gpi0_level,
            raw_max_current_mA=raw_max if raw_max != -float("inf") else None,
            raw_min_current_mA=raw_min if raw_min != float("inf") else None,
            raw_sample_count=total_raw_samples,
        )

    def _capture_hardware_statistics(
        self,
        duration_s: float,
        stop_condition: Optional[Callable[[], bool]],
        chunk_callback: Optional[Callable[[SampleChunk], None]],
        abort_event: Optional[threading.Event],
        raw_si_callback: Optional[
            Callable[[Sequence[float], Sequence[float], Optional[Sequence[float]]], None]
        ] = None,
    ) -> SampleChunk:
        """使用 JS220 硬件片上统计模式 (statistics callback) 采集数据。"""
        dev = self._device
        all_ts: List[float] = []
        all_i: List[float] = []
        all_v: List[float] = []
        all_p: List[float] = []
        raw_max = -float("inf")
        raw_min = float("inf")
        total_raw_samples = 0
        lock = threading.Lock()

        def _on_stats(stats: dict) -> None:
            nonlocal raw_max, raw_min, total_raw_samples
            try:
                signals = stats.get("signals", {})
                cur_sig = signals.get("current", {})
                volt_sig = signals.get("voltage", {})
                pwr_sig = signals.get("power", {})

                i_mean_mA = float(cur_sig.get("µ", {}).get("value", 0.0)) * 1000.0
                i_max_mA = float(cur_sig.get("max", {}).get("value", i_mean_mA / 1000.0)) * 1000.0
                i_min_mA = float(cur_sig.get("min", {}).get("value", i_mean_mA / 1000.0)) * 1000.0
                v_mean_V = float(volt_sig.get("µ", {}).get("value", 3.3))
                p_mean_mW = float(pwr_sig.get("µ", {}).get("value", (i_mean_mA / 1000.0) * v_mean_V)) * 1000.0

                ts_now = time.time()
                with lock:
                    all_ts.append(ts_now)
                    all_i.append(i_mean_mA)
                    all_v.append(v_mean_V)
                    all_p.append(p_mean_mW)
                    if not math.isnan(i_max_mA):
                        raw_max = max(raw_max, i_max_mA)
                    if not math.isnan(i_min_mA):
                        raw_min = min(raw_min, i_min_mA)
                    samples_range = stats.get("time", {}).get("samples", {}).get("value", [0, 0])
                    if isinstance(samples_range, (list, tuple)) and len(samples_range) == 2:
                        total_raw_samples += max(1, int(samples_range[1] - samples_range[0]))
                    else:
                        total_raw_samples += 1

                if chunk_callback:
                    chunk = SampleChunk(
                        timestamps_s=[ts_now],
                        current_mA=[i_mean_mA],
                        voltage_V=[v_mean_V],
                        power_mW=[p_mean_mW],
                        gpi0=self._latest_gpi0_level,
                        raw_max_current_mA=i_max_mA,
                        raw_min_current_mA=i_min_mA,
                        raw_sample_count=1,
                    )
                    chunk_callback(chunk)
            except Exception as exc:
                logger.debug("处理 JS220 statistics 回调异常: %s", exc)

        dev.statistics_callback_register(_on_stats)
        try:
            start_t = time.monotonic()
            while True:
                if abort_event and abort_event.is_set():
                    break
                elapsed = time.monotonic() - start_t
                if elapsed >= duration_s:
                    break
                if stop_condition and elapsed > 0.05 and stop_condition():
                    break
                time.sleep(0.02)
        finally:
            try:
                dev.statistics_callback_unregister(_on_stats)
            except Exception:
                pass

        with lock:
            if not all_ts:
                now = time.time()
                return SampleChunk(
                    timestamps_s=[now],
                    current_mA=[0.0],
                    voltage_V=[0.0],
                    power_mW=[0.0],
                    raw_sample_count=0,
                )
            si_i = [x / 1000.0 for x in all_i]
            si_v = list(all_v)
            si_p = [x / 1000.0 for x in all_p]
            res_chunk = SampleChunk(
                timestamps_s=all_ts,
                current_mA=all_i,
                voltage_V=all_v,
                power_mW=all_p,
                gpi0=self._latest_gpi0_level,
                raw_max_current_mA=raw_max if raw_max != -float("inf") else None,
                raw_min_current_mA=raw_min if raw_min != float("inf") else None,
                raw_sample_count=total_raw_samples,
            )

        if raw_si_callback and si_i:
            try:
                raw_si_callback(si_i, si_v, si_p)
            except Exception as exc:
                logger.debug("raw_si_callback (statistics) 异常: %s", exc)
        return res_chunk

    def _capture_hardware_stream(
        self,
        duration_s: float,
        stop_condition: Optional[Callable[[], bool]],
        chunk_callback: Optional[Callable[[SampleChunk], None]],
        abort_event: Optional[threading.Event],
        raw_si_callback: Optional[
            Callable[[Sequence[float], Sequence[float], Optional[Sequence[float]]], None]
        ] = None,
    ) -> SampleChunk:
        """使用 JS220 高速连续流模式 (stream) 采集数据。"""
        dev = self._device
        cfg = self._sampling_config
        sample_rate = self.get_jls_sample_rate()
        downsample_hz = max(10, min(int(cfg.downsample_hz), sample_rate))
        decimate_factor = max(1, sample_rate // downsample_hz)

        all_ts: List[float] = []
        all_i: List[float] = []
        all_v: List[float] = []
        all_p: List[float] = []
        raw_max = -float("inf")
        raw_min = float("inf")
        total_raw_samples = 0

        dev.start()
        try:
            sb = getattr(dev, "stream_buffer", None)
            start_monotonic = time.monotonic()
            last_sample_id: Optional[int] = None
            if sb is not None:
                _, last_sample_id = sb.sample_id_range

            while True:
                if abort_event and abort_event.is_set():
                    break
                elapsed = time.monotonic() - start_monotonic
                if elapsed >= duration_s:
                    break
                if stop_condition and elapsed > 0.05 and stop_condition():
                    break

                time.sleep(0.1)
                if sb is None:
                    data = dev.read(duration=0.1, out_format="samples_get")
                    cur_A = data["signals"]["current"]["value"]
                    volt_V = data["signals"]["voltage"]["value"]
                    pwr_W = data["signals"].get("power", {}).get("value")
                else:
                    s_min, s_max = sb.sample_id_range
                    if last_sample_id is None or last_sample_id < s_min:
                        last_sample_id = s_min
                    if s_max <= last_sample_id:
                        continue
                    p_buf = sb.buffers.get((3, 0)) if hasattr(sb, "buffers") else None
                    req_fields = (
                        ["current", "voltage", "power"]
                        if (p_buf is not None and getattr(p_buf, "active", False))
                        else ["current", "voltage"]
                    )
                    raw_block = sb.samples_get(last_sample_id, s_max, fields=req_fields)
                    last_sample_id = s_max
                    cur_A = raw_block["signals"]["current"]["value"]
                    volt_V = raw_block["signals"]["voltage"]["value"]
                    pwr_W = raw_block["signals"]["power"]["value"] if "power" in raw_block["signals"] else None

                if raw_si_callback is not None and len(cur_A) > 0:
                    try:
                        raw_si_callback(cur_A, volt_V, pwr_W)
                    except Exception as exc:
                        logger.debug("raw_si_callback (stream) 异常: %s", exc)

                if HAS_NUMPY:
                    cur_A_arr = np.asarray(cur_A, dtype=np.float64)
                    volt_V_arr = np.asarray(volt_V, dtype=np.float64)
                    valid_mask = ~np.isnan(cur_A_arr) & ~np.isnan(volt_V_arr)
                    cur_A_arr = cur_A_arr[valid_mask]
                    volt_V_arr = volt_V_arr[valid_mask]
                    if len(cur_A_arr) == 0:
                        continue
                    cur_mA_full = cur_A_arr * 1000.0
                    block_max = float(np.max(cur_mA_full))
                    block_min = float(np.min(cur_mA_full))
                    n_raw = len(cur_mA_full)

                    if decimate_factor > 1 and n_raw >= decimate_factor:
                        n_groups = n_raw // decimate_factor
                        trim = n_groups * decimate_factor
                        cur_ds = cur_mA_full[:trim].reshape(n_groups, decimate_factor).mean(axis=1).tolist()
                        volt_ds = volt_V_arr[:trim].reshape(n_groups, decimate_factor).mean(axis=1).tolist()
                    else:
                        cur_ds = cur_mA_full.tolist()
                        volt_ds = volt_V_arr.tolist()
                else:
                    pairs = [
                        (float(c) * 1000.0, float(v))
                        for c, v in zip(cur_A, volt_V)
                        if not (math.isnan(float(c)) or math.isnan(float(v)))
                    ]
                    if not pairs:
                        continue
                    cur_mA_full_list = [p[0] for p in pairs]
                    volt_V_list = [p[1] for p in pairs]
                    block_max = max(cur_mA_full_list)
                    block_min = min(cur_mA_full_list)
                    n_raw = len(cur_mA_full_list)
                    cur_ds = []
                    volt_ds = []
                    for i in range(0, n_raw, decimate_factor):
                        sub_c = cur_mA_full_list[i : i + decimate_factor]
                        sub_v = volt_V_list[i : i + decimate_factor]
                        cur_ds.append(sum(sub_c) / len(sub_c))
                        volt_ds.append(sum(sub_v) / len(sub_v))

                raw_max = max(raw_max, block_max)
                raw_min = min(raw_min, block_min)
                total_raw_samples += n_raw

                pwr_ds = [c * v for c, v in zip(cur_ds, volt_ds)]
                now_wall = time.time()
                block_dur = n_raw / float(sample_rate)
                n_ds = len(cur_ds)
                dt_ds = block_dur / max(1, n_ds)
                ts_ds = [now_wall - block_dur + i * dt_ds for i in range(n_ds)]

                all_ts.extend(ts_ds)
                all_i.extend(cur_ds)
                all_v.extend(volt_ds)
                all_p.extend(pwr_ds)

                if chunk_callback:
                    chunk_callback(
                        SampleChunk(
                            timestamps_s=ts_ds,
                            current_mA=cur_ds,
                            voltage_V=volt_ds,
                            power_mW=pwr_ds,
                            gpi0=self._latest_gpi0_level,
                            raw_max_current_mA=block_max,
                            raw_min_current_mA=block_min,
                            raw_sample_count=n_raw,
                        )
                    )
        finally:
            try:
                dev.stop()
                time.sleep(0.03)
            except Exception:
                pass

        if not all_ts:
            now = time.time()
            return SampleChunk(
                timestamps_s=[now],
                current_mA=[0.0],
                voltage_V=[0.0],
                power_mW=[0.0],
                raw_sample_count=0,
            )

        return SampleChunk(
            timestamps_s=all_ts,
            current_mA=all_i,
            voltage_V=all_v,
            power_mW=all_p,
            gpi0=self._latest_gpi0_level,
            raw_max_current_mA=raw_max if raw_max != -float("inf") else None,
            raw_min_current_mA=raw_min if raw_min != float("inf") else None,
            raw_sample_count=total_raw_samples,
        )

    def close(self) -> None:
        """安全关闭 Joulescope 连接。"""
        with self._lock:
            if self._device is not None:
                try:
                    self._device.stop()
                    time.sleep(0.03)
                except Exception:
                    pass
                try:
                    self._device.close()
                except Exception as exc:
                    logger.debug("关闭 Joulescope 设备异常: %s", exc)
                self._device = None
            self._is_open = False
