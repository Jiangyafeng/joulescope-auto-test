"""
核心数据模型定义：设备信息、采样配置、ESP32 串口配置、测试阶段、统计指标与会话结果。
支持与 YAML / JSON 配置文件的序列化与反序列化。
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml


@dataclass
class DeviceInfo:
    """Joulescope 设备识别信息。"""

    model: str = "JS220"
    serial_number: str = "UNKNOWN"
    device_path: str = ""
    hardware_version: str = "1.0"
    firmware_version: str = "1.0.0"
    driver_version: str = ""
    is_mock: bool = False

    @property
    def display_name(self) -> str:
        suffix = " (模拟设备)" if self.is_mock else ""
        return f"{self.model} [SN: {self.serial_number}]{suffix}"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DeviceInfo":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class SamplingConfig:
    """Joulescope JS220 采样模式与量程参数配置。"""

    # 采样模式: "stream" (高速连续流模式) 或 "statistics" (片上统计模式)
    mode: str = "stream"
    # 硬件原始采样率 (Hz): JS220 支持 1000000, 500000, 200000, 100000, 50000, 10000, 1000 等
    sample_rate: int = 100000
    # 内存/CSV 时间序列降采样保存频率 (Hz)，既保证积分精度又避免超大 CSV 文件
    downsample_hz: int = 1000
    # statistics 模式下的统计上报频率 (Hz): 1.0, 2.0, 10.0, 20.0, 100.0
    stats_rate_hz: float = 10.0
    # 电流量程: "auto", "10 A", "180 mA", "18 mA", "1.8 mA", "180 µA", "18 µA"
    current_range: str = "auto"
    # 电压量程: "15 V", "5 V"
    voltage_range: str = "15 V"
    # 供电输出使能 (JS220 默认闭合电路传输电流)
    sensor_power_on: bool = True
    # 是否同步录制官方 Joulescope UI 可直接打开的 .jls 原始波形文件（默认开启）
    save_jls: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SamplingConfig":
        if not data:
            return cls()
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class SerialConfig:
    """ESP32 被测设备 (DUT) 串口通信与控制配置。"""

    enabled: bool = True
    port: str = "AUTO"
    baudrate: int = 115200
    bytesize: int = 8
    stopbits: float = 1.0
    parity: str = "N"
    # 每轮测试开始前是否通过 DTR/RTS 自动复位 ESP32
    reset_before_round: bool = False
    # 复位后等待启动时间 (s)
    boot_wait_s: float = 2.0
    # 指令结尾换行符
    line_ending: str = "\r\n"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SerialConfig":
        if not data:
            return cls()
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class TestStage:
    """单个功耗测试阶段定义。"""

    name: str = "Stage_1"
    description: str = ""
    # 进入阶段时通过串口发送给 ESP32 的指令（留空则不发送）
    uart_cmd: str = ""
    # 阶段开始触发方式: "immediate" (发送指令后等待 settle_time_s),
    # "uart_regex" (匹配串口输出关键字/正则), "gpi_high" (JS220 GPI0 高电平), "gpi_low" (JS220 GPI0 低电平)
    start_trigger: str = "immediate"
    start_uart_regex: str = ""
    start_timeout_s: float = 10.0
    # 触发或发送指令后的稳定等待时间 (s)，等待稳定后才正式计入阶段采样
    settle_time_s: float = 0.5
    # 阶段正式采样时长 (s)
    duration_s: float = 5.0
    # 阶段提前结束触发方式: "duration" (固定时长), "uart_regex" (串口日志正则), "gpi_high", "gpi_low"
    stop_trigger: str = "duration"
    stop_uart_regex: str = ""
    # 参考/预期平均电流 (mA)，用于报告判定与模拟模式仿真
    expected_avg_mA: Optional[float] = None
    # 允许偏差百分比 (%)，例如 15.0 表示 ±15%
    tolerance_pct: float = 20.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TestStage":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        if valid.get("expected_avg_mA") == "" or valid.get("expected_avg_mA") is None:
            valid["expected_avg_mA"] = None
        else:
            try:
                valid["expected_avg_mA"] = float(valid["expected_avg_mA"])
            except (ValueError, TypeError):
                valid["expected_avg_mA"] = None
        return cls(**valid)


@dataclass
class StageMetrics:
    """单个测试阶段在某一轮的功耗统计指标。"""

    firmware_version: str = "v1.0.0"
    round_idx: int = 1
    stage_idx: int = 1
    stage_name: str = ""
    description: str = ""
    uart_cmd: str = ""
    start_time_iso: str = ""
    duration_s: float = 0.0
    sample_count: int = 0

    # 电流统计 (mA)
    avg_current_mA: float = 0.0
    max_current_mA: float = 0.0
    min_current_mA: float = 0.0
    std_current_mA: float = 0.0
    p95_current_mA: float = 0.0
    p99_current_mA: float = 0.0

    # 电压与功率统计 (V, mW)
    avg_voltage_V: float = 0.0
    min_voltage_V: float = 0.0
    max_voltage_V: float = 0.0
    avg_power_mW: float = 0.0
    max_power_mW: float = 0.0

    # 电荷与能耗统计 (mC, mAh, mJ, mWh)
    charge_mC: float = 0.0
    charge_mAh: float = 0.0
    energy_mJ: float = 0.0
    energy_mWh: float = 0.0

    # 参考值与判定
    expected_avg_mA: Optional[float] = None
    deviation_pct: Optional[float] = None
    pass_status: str = "N/A"

    # 关联的数据与图表文件相对/绝对路径
    csv_file: str = ""
    plot_file: str = ""
    jls_file: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StageMetrics":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class TestSessionConfig:
    """完整测试任务配置（包含多轮参数、固件版本、硬件配置及阶段列表）。"""

    session_name: str = "ESP32_Power_Test"
    firmware_version: str = "v1.0.0"
    rounds: int = 1
    inter_round_delay_s: float = 1.0
    output_dir: str = "results"
    use_mock_device: bool = False
    device_serial_filter: str = ""
    sampling: SamplingConfig = field(default_factory=SamplingConfig)
    serial: SerialConfig = field(default_factory=SerialConfig)
    stages: List[TestStage] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_name": self.session_name,
            "firmware_version": self.firmware_version,
            "rounds": self.rounds,
            "inter_round_delay_s": self.inter_round_delay_s,
            "output_dir": self.output_dir,
            "use_mock_device": self.use_mock_device,
            "device_serial_filter": self.device_serial_filter,
            "sampling": self.sampling.to_dict(),
            "serial": self.serial.to_dict(),
            "stages": [s.to_dict() for s in self.stages],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TestSessionConfig":
        sampling = SamplingConfig.from_dict(data.get("sampling") or {})
        serial = SerialConfig.from_dict(data.get("serial") or {})
        stages = [TestStage.from_dict(s) for s in (data.get("stages") or [])]
        return cls(
            session_name=data.get("session_name", "ESP32_Power_Test"),
            firmware_version=data.get("firmware_version", "v1.0.0"),
            rounds=int(data.get("rounds", 1)),
            inter_round_delay_s=float(data.get("inter_round_delay_s", 1.0)),
            output_dir=data.get("output_dir", "results"),
            use_mock_device=bool(data.get("use_mock_device", False)),
            device_serial_filter=str(data.get("device_serial_filter", "")),
            sampling=sampling,
            serial=serial,
            stages=stages,
        )

    @staticmethod
    def safe_config_stem(name: str, fallback: str = "custom_project") -> str:
        """将工程名称转换为合法的 YAML 文件名（不含扩展名）。"""
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (name or "").strip())
        cleaned = re.sub(r"[\s_]+", "_", cleaned).strip("._ ")
        return cleaned or fallback

    @classmethod
    def create_empty(
        cls,
        session_name: str = "Custom_Power_Test",
        firmware_version: str = "v1.0.0",
        rounds: int = 1,
        inter_round_delay_s: float = 1.0,
        sampling: Optional[SamplingConfig] = None,
        serial: Optional[SerialConfig] = None,
        use_mock_device: bool = False,
        device_serial_filter: str = "",
    ) -> "TestSessionConfig":
        """创建一个不含任何预设测试阶段的空白工程配置。"""
        return cls(
            session_name=session_name.strip() or "Custom_Power_Test",
            firmware_version=firmware_version.strip() or "v1.0.0",
            rounds=max(1, int(rounds)),
            inter_round_delay_s=max(0.0, float(inter_round_delay_s)),
            output_dir="results",
            use_mock_device=bool(use_mock_device),
            device_serial_filter=device_serial_filter,
            sampling=sampling or SamplingConfig(),
            serial=serial or SerialConfig(),
            stages=[],
        )

    @staticmethod
    def list_config_projects(configs_dir: str | Path) -> List[Tuple[str, Path]]:
        """扫描 configs 目录下的所有 YAML 测试工程文件，返回 (显示名称, 文件路径) 列表。"""
        cfg_dir = Path(configs_dir)
        if not cfg_dir.exists():
            return []

        builtin_labels = [
            ("default_esp32_test.yaml", "默认示例配置 (5阶段)"),
            ("example_freq_sweep.yaml", "CPU 频段扫描示例"),
        ]
        builtin_map = dict(builtin_labels)

        all_files = sorted(
            [p for p in cfg_dir.iterdir() if p.is_file() and p.suffix.lower() in (".yaml", ".yml")],
            key=lambda p: p.name.lower(),
        )
        file_by_name = {p.name: p for p in all_files}

        entries: List[Tuple[str, Path]] = []
        # 1. 内置预设排在前面
        for fname, title in builtin_labels:
            p = file_by_name.get(fname)
            if p is not None:
                entries.append((f"{title} [{fname}]", p))

        # 2. 用户自定义 / 新建工程排在后面
        for p in all_files:
            if p.name in builtin_map:
                continue
            label_title = p.stem
            stage_cnt: Optional[int] = None
            try:
                with open(p, "r", encoding="utf-8") as f:
                    raw = yaml.safe_load(f) or {}
                if isinstance(raw, dict):
                    s_name = str(raw.get("session_name") or "").strip()
                    if s_name:
                        label_title = s_name
                    stages_raw = raw.get("stages")
                    if isinstance(stages_raw, list):
                        stage_cnt = len(stages_raw)
            except Exception:
                pass

            if stage_cnt is not None:
                entries.append((f"{label_title} ({stage_cnt}阶段) [{p.name}]", p))
            else:
                entries.append((f"{label_title} [{p.name}]", p))

        return entries

    @classmethod
    def suggest_unique_project_name(
        cls, configs_dir: str | Path, base_name: str = "Custom_Power_Test"
    ) -> str:
        """在 configs 目录下生成一个尚未占用的默认空工程名称。"""
        cfg_dir = Path(configs_dir)
        stem = cls.safe_config_stem(base_name)
        if not (cfg_dir / f"{stem}.yaml").exists() and not (cfg_dir / f"{stem}.yml").exists():
            return base_name
        idx = 2
        while True:
            cand = f"{base_name}_{idx}"
            cand_stem = cls.safe_config_stem(cand)
            if not (cfg_dir / f"{cand_stem}.yaml").exists() and not (cfg_dir / f"{cand_stem}.yml").exists():
                return cand
            idx += 1

    def save_yaml(self, path: str | Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                self.to_dict(),
                f,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            )

    @classmethod
    def load_yaml(cls, path: str | Path) -> "TestSessionConfig":
        target = Path(path)
        if target.suffix.lower() == ".txt":
            return cls.load_from_txt(target)
        with open(target, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return cls.from_dict(data)

    @classmethod
    def load_from_txt(cls, path: str | Path) -> "TestSessionConfig":
        """
        支持从纯文本指令列表 (.txt) 导入测试阶段配置。
        每行支持以下格式（以 '#' 开头的注释行和空行将被忽略）：
          1. 仅串口指令：
             power_mode idle
          2. 管道符分隔（阶段名 | 串口指令 | 采样时长s | 预期电流mA）：
             Active_Idle | power_mode idle | 3.0 | 30.0
        """
        target = Path(path)
        stages: List[TestStage] = []
        with open(target, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if "|" in line:
                    parts = [p.strip() for p in line.split("|")]
                    name = parts[0] or f"Stage_{len(stages) + 1}"
                    cmd_clean = parts[1] if len(parts) > 1 else ""
                    try:
                        duration_s = float(parts[2]) if len(parts) > 2 and parts[2] else 3.0
                    except ValueError:
                        duration_s = 3.0
                    expected_ma: Optional[float] = None
                    if len(parts) > 3 and parts[3]:
                        try:
                            expected_ma = float(parts[3])
                        except ValueError:
                            expected_ma = None
                else:
                    name = f"Stage_{len(stages) + 1}"
                    cmd_clean = line
                    duration_s = 3.0
                    expected_ma = None

                stages.append(
                    TestStage(
                        name=name,
                        description=cmd_clean,
                        uart_cmd=cmd_clean,
                        start_trigger="immediate",
                        start_uart_regex="",
                        start_timeout_s=8.0,
                        settle_time_s=0.5,
                        duration_s=duration_s,
                        stop_trigger="duration",
                        expected_avg_mA=expected_ma,
                        tolerance_pct=20.0,
                    )
                )

        return cls(
            session_name=f"ESP32_PowerTest_{target.stem}",
            firmware_version=f"v1.0.0_{target.stem}",
            rounds=1,
            inter_round_delay_s=1.0,
            output_dir="results",
            use_mock_device=False,
            stages=stages,
        )


@dataclass
class TestSessionResult:
    """一次完整测试会话（含多轮、多阶段）的汇总结果对象。"""

    session_id: str
    session_name: str
    firmware_version: str
    created_at: str
    device_info: DeviceInfo
    config: TestSessionConfig
    stage_metrics: List[StageMetrics] = field(default_factory=list)
    aggregated_stages: List[Dict[str, Any]] = field(default_factory=list)
    session_dir: str = ""
    summary_json_path: str = ""
    excel_report_path: str = ""
    full_csv_path: str = ""
    full_jls_path: str = ""
    overview_plot_path: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "session_name": self.session_name,
            "firmware_version": self.firmware_version,
            "created_at": self.created_at,
            "device_info": self.device_info.to_dict(),
            "config": self.config.to_dict(),
            "stage_metrics": [m.to_dict() for m in self.stage_metrics],
            "aggregated_stages": self.aggregated_stages,
            "session_dir": self.session_dir,
            "summary_json_path": self.summary_json_path,
            "excel_report_path": self.excel_report_path,
            "full_csv_path": self.full_csv_path,
            "full_jls_path": self.full_jls_path,
            "overview_plot_path": self.overview_plot_path,
        }

    def save_json(self, path: str | Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)

    @classmethod
    def load_json(cls, path: str | Path) -> "TestSessionResult":
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return cls(
            session_id=data.get("session_id", ""),
            session_name=data.get("session_name", ""),
            firmware_version=data.get("firmware_version", "v1.0.0"),
            created_at=data.get("created_at", ""),
            device_info=DeviceInfo.from_dict(data.get("device_info", {})),
            config=TestSessionConfig.from_dict(data.get("config", {})),
            stage_metrics=[
                StageMetrics.from_dict(m) for m in data.get("stage_metrics", [])
            ],
            aggregated_stages=data.get("aggregated_stages", []),
            session_dir=data.get("session_dir", ""),
            summary_json_path=str(path),
            excel_report_path=data.get("excel_report_path", ""),
            full_csv_path=data.get("full_csv_path", ""),
            full_jls_path=data.get("full_jls_path", ""),
            overview_plot_path=data.get("overview_plot_path", ""),
        )
