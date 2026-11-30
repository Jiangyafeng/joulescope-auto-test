"""
Joulescope JS220 - ESP32 自动化功耗测试平台统一入口 (Windows GUI + CLI 双模式)。

用法示例：
1. 启动桌面可视化 GUI (默认):
   python main.py
   python main.py gui

2. 扫描当前连接的 Joulescope 设备型号、序列号及 ESP32 串口:
   python main.py devices

3. 命令行无人值守执行多轮分阶段测试:
   python main.py run --config configs/default_esp32_test.yaml --firmware v1.0.0_base --rounds 2
   python main.py run --config configs/default_esp32_test.yaml --firmware v2.0.0_opt --rounds 2 --mock

4. 命令行多固件版本对比并生成对比 Excel 报告:
   python main.py compare --sessions results/xxx_v1/session_summary.json results/xxx_v2/session_summary.json --output results/firmware_compare.xlsx
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import List

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.analyzer import PowerAnalyzer
from core.dut_serial import Esp32SerialController
from core.js220_driver import JS220Controller
from core.models import TestSessionConfig, TestSessionResult
from core.orchestrator import TestOrchestrator
from core.reporter import TestReporter


def setup_logging(verbose: bool = False) -> None:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            reconf = getattr(stream, "reconfigure", None)
            if callable(reconf):
                try:
                    reconf(errors="replace")
                except Exception:
                    pass
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def cmd_devices(args: argparse.Namespace) -> int:
    print("=" * 72)
    print("  Joulescope 设备扫描与 ESP32 串口检测 (Windows)")
    print("=" * 72)

    js_devices = JS220Controller.scan_devices(include_mock=args.mock)
    print(f"\n[1] 已识别 Joulescope 设备 ({len(js_devices)} 台):")
    if not js_devices:
        print("  - 未检测到物理连接设备 (可使用 --mock 启用虚拟 JS220 进行调试)")
    else:
        for idx, d in enumerate(js_devices, start=1):
            mode_tag = "模拟设备" if d.is_mock else "实体硬件"
            print(
                f"  [{idx}] 型号: {d.model:<8} | 序列号(SN): {d.serial_number:<18} | "
                f"类型: {mode_tag} | 驱动版本: {d.driver_version}"
            )

    ports = Esp32SerialController.list_ports(include_mock=args.mock)
    auto_port = Esp32SerialController.auto_detect_port()
    print(f"\n[2] 可用串口列表 ({len(ports)} 个, 自动优选 ESP32 端口: {auto_port or '无'}):")
    for p in ports:
        print(f"  - {p['port']:<10} : {p['description']} ({p['hwid']})")

    print("=" * 72)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config)
    if not cfg_path.is_absolute():
        cfg_path = BASE_DIR / cfg_path
    if not cfg_path.exists():
        print(f"[错误] 找不到测试配置文件: {cfg_path}", file=sys.stderr)
        return 1

    cfg = TestSessionConfig.load_yaml(cfg_path)

    # 命令行覆盖参数
    if args.firmware:
        cfg.firmware_version = args.firmware
    if args.session_name:
        cfg.session_name = args.session_name
    if args.rounds is not None:
        cfg.rounds = args.rounds
    if args.mock:
        cfg.use_mock_device = True
    if args.serial_number:
        cfg.device_serial_filter = args.serial_number
    if args.mode:
        cfg.sampling.mode = args.mode
    if args.sample_rate is not None:
        cfg.sampling.sample_rate = args.sample_rate
    if args.downsample is not None:
        cfg.sampling.downsample_hz = args.downsample
    if args.current_range:
        cfg.sampling.current_range = args.current_range
    if args.jls is not None:
        cfg.sampling.save_jls = bool(args.jls)
    if args.port:
        cfg.serial.port = args.port
    if args.baud is not None:
        cfg.serial.baudrate = args.baud
    if args.duration is not None:
        for st in cfg.stages:
            st.duration_s = float(args.duration)
    if args.output_dir:
        cfg.output_dir = args.output_dir

    orchestrator = TestOrchestrator()
    orchestrator.on_serial_log = lambda line: print(f"  [UART] {line}")

    result = orchestrator.run_session(cfg, base_dir=BASE_DIR)

    print("\n" + "=" * 88)
    print(f"  测试汇总结果 | 固件版本: {result.firmware_version} | 设备: {result.device_info.display_name}")
    print("=" * 88)
    print(
        f"{'阶段序号':<6} {'阶段名称':<26} {'平均电流(mA)':>12} {'最大电流(mA)':>12} "
        f"{'最小电流(mA)':>12} {'平均能耗(mWh)':>14} {'偏差(%)':>9}"
    )
    print("-" * 88)
    for row in result.aggregated_stages:
        dev_str = f"{row['deviation_pct']:+.2f}%" if row.get("deviation_pct") is not None else "—"
        print(
            f"{row['stage_idx']:<6} {row['stage_name'][:25]:<26} "
            f"{row['avg_current_mA']:>12.4f} {row['max_current_mA']:>12.4f} "
            f"{row['min_current_mA']:>12.4f} {row['energy_mWh']:>14.6f} {dev_str:>9}"
        )
    print("=" * 88)
    print(f"- 会话摘要 JSON : {result.summary_json_path}")
    print(f"- 全量原始 CSV  : {result.full_csv_path}")
    if result.full_jls_path:
        print(f"- 全流程 JLS 波形: {result.full_jls_path}")
        print(f"- 分阶段 JLS 目录: {Path(result.session_dir) / 'jls'}")
    print(f"- 阶段曲线总览图: {result.overview_plot_path}")
    print(f"- Excel 汇总报告: {result.excel_report_path}")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    session_paths: List[Path] = []
    if args.sessions:
        for p_str in args.sessions:
            p = Path(p_str)
            if not p.is_absolute():
                p = BASE_DIR / p
            if p.is_dir():
                p = p / "session_summary.json"
            if p.exists():
                session_paths.append(p)
            else:
                print(f"[警告] 找不到会话文件: {p}", file=sys.stderr)
    else:
        res_dir = BASE_DIR / "results"
        if res_dir.exists():
            session_paths = sorted(res_dir.glob("*/session_summary.json"))

    if len(session_paths) < 1:
        print("[错误] 未找到可用于对比的 session_summary.json，请先执行测试或通过 --sessions 指定路径。", file=sys.stderr)
        return 1

    sessions: List[TestSessionResult] = [TestSessionResult.load_json(p) for p in session_paths]
    out_path = Path(args.output)
    if not out_path.is_absolute():
        out_path = BASE_DIR / out_path

    excel_file = TestReporter.generate_excel_report(
        session_dir=out_path.parent,
        primary_session=sessions[0],
        comparison_sessions=sessions,
        report_filename=out_path.name,
    )

    comp_rows = PowerAnalyzer.compare_firmwares(sessions, baseline_index=0)
    print("\n" + "=" * 96)
    print(f"  多固件版本对比报告 (基准固件: {sessions[0].firmware_version} | 共 {len(sessions)} 个版本)")
    print("=" * 96)
    for row in comp_rows:
        base_ma = row["baseline_avg_mA"]
        base_str = f"{base_ma:.4f} mA" if base_ma is not None else "—"
        details = []
        for fw_item in row["firmwares"][1:]:
            if fw_item["avg_current_mA"] is not None:
                details.append(
                    f"{fw_item['firmware_version']}: {fw_item['avg_current_mA']:.4f} mA "
                    f"({fw_item['delta_mA']:+.4f} mA / {fw_item['delta_pct']:+.2f}%)"
                )
        joined = " | ".join(details) if details else "仅单个基准版本"
        print(f"• {row['stage_name']:<26} | 基准: {base_str:<12} -> {joined}")
    print("=" * 96)
    print(f"已生成多固件对比 Excel 报告: {excel_file}")
    return 0


def cmd_gui() -> int:
    try:
        from PySide6.QtWidgets import QApplication
        from gui.main_window import MainWindow

        app = QApplication(sys.argv)
        app.setApplicationName("Joulescope JS220 ESP32 Power Automation")
        win = MainWindow(base_dir=BASE_DIR)
        win.show()
        return app.exec()
    except ImportError:
        from gui.tk_main_window import TkMainWindow

        win = TkMainWindow(base_dir=BASE_DIR)
        return win.run()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Joulescope JS220 - ESP32 自动化功耗测试平台 (Windows GUI & CLI)"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="输出详细调试日志")
    subparsers = parser.add_subparsers(dest="subcommand")

    # gui 子命令
    subparsers.add_parser("gui", help="启动桌面可视化图形界面 (默认)")

    # devices 子命令
    p_dev = subparsers.add_parser("devices", help="扫描并显示 Joulescope 设备型号/序列号及可用串口")
    p_dev.add_argument("--mock", action="store_true", help="同时包含模拟设备信息")

    # run 子命令
    p_run = subparsers.add_parser("run", help="按 YAML 配置执行多轮分阶段自动化功耗测试")
    p_run.add_argument(
        "-c",
        "--config",
        default="configs/default_esp32_test.yaml",
        help="测试配置 YAML 路径 (默认: configs/default_esp32_test.yaml)",
    )
    p_run.add_argument("-f", "--firmware", help="指定本次测试的 ESP32 固件版本号 (如 v1.0.0)")
    p_run.add_argument("-n", "--session-name", help="测试任务名称")
    p_run.add_argument("-r", "--rounds", type=int, help="测试轮数 (Rounds)")
    p_run.add_argument("--mode", choices=["stream", "statistics"], help="采样模式: stream 或 statistics")
    p_run.add_argument("--sample-rate", type=int, help="JS220 硬件采样率 Hz (如 1000000, 100000)")
    p_run.add_argument("--downsample", type=int, help="CSV 时序降采样频率 Hz (如 1000)")
    p_run.add_argument("--current-range", help="电流量程 (如 auto, 180 mA, 18 mA)")
    p_run.add_argument(
        "--jls",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="是否同步录制官方 Joulescope (.jls) 波形文件 (默认开启 --jls，可用 --no-jls 关闭)",
    )
    p_run.add_argument("-p", "--port", help="ESP32 串口号 (如 COM3, AUTO, MOCK)")
    p_run.add_argument("-b", "--baud", type=int, help="ESP32 串口波特率 (默认 115200)")
    p_run.add_argument("-d", "--duration", type=float, help="统一覆盖所有阶段的采样时长 (秒)")
    p_run.add_argument("--serial-number", help="指定连接的 Joulescope 序列号")
    p_run.add_argument("--mock", action="store_true", help="使用内置 JS220 模拟设备模式运行")
    p_run.add_argument("-o", "--output-dir", help="结果输出根目录 (默认: results)")

    # compare 子命令
    p_cmp = subparsers.add_parser("compare", help="对比多个固件版本的测试结果并生成对比 Excel 报告")
    p_cmp.add_argument(
        "-s",
        "--sessions",
        nargs="*",
        help="多个会话目录或 session_summary.json 文件路径 (留空则自动扫描 results 目录)",
    )
    p_cmp.add_argument(
        "-o",
        "--output",
        default="results/ESP32_多固件版本对比汇总报告.xlsx",
        help="输出的对比 Excel 报告文件路径",
    )

    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    setup_logging(verbose=args.verbose)

    if args.subcommand in (None, "gui"):
        return cmd_gui()
    if args.subcommand == "devices":
        return cmd_devices(args)
    if args.subcommand == "run":
        return cmd_run(args)
    if args.subcommand == "compare":
        return cmd_compare(args)

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
