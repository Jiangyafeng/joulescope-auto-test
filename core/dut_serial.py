"""
ESP32 被测设备 (DUT) 串口通信与触发控制模块。
支持：
1. 自动扫描并优先识别 ESP32 常见串口芯片 (CP210x, CH340, CH343, USB JTAG/serial)。
2. 发送阶段测试指令 (如 power_mode light_sleep)。
3. 后台异步监听串口日志流，支持基于正则表达式的阶段开始触发与阶段停止触发。
4. 支持 DTR/RTS 硬件复位 ESP32。
5. 支持虚拟串口模式 (MOCK)，在未连接实体 ESP32 时自动回环生成状态日志以验证触发逻辑。
"""

from __future__ import annotations

import collections
import logging
import re
import threading
import time
from typing import Callable, Deque, Dict, List, Optional

from .models import SerialConfig

logger = logging.getLogger(__name__)

try:
    import serial
    import serial.tools.list_ports

    HAS_PYSERIAL = True
except ImportError:
    serial = None
    HAS_PYSERIAL = False


class Esp32SerialController:
    """ESP32 串口收发、日志监听与正则匹配触发器。"""

    ESP_USB_KEYWORDS = (
        "cp210",
        "ch340",
        "ch343",
        "ch9102",
        "ftdi",
        "usb jtag",
        "usb serial",
        "silicon labs",
        "espressif",
    )

    def __init__(self, use_mock: bool = False) -> None:
        self._use_mock = use_mock
        self._config = SerialConfig()
        self._ser = None
        self._is_open = False
        self._stop_reader = threading.Event()
        self._reader_thread: Optional[threading.Thread] = None

        self._line_buffer: Deque[str] = collections.deque(maxlen=2000)
        self._recent_since_mark: List[str] = []
        self._buf_lock = threading.Lock()
        self._line_event = threading.Condition(self._buf_lock)
        self._log_callbacks: List[Callable[[str], None]] = []

    @staticmethod
    def list_ports(include_mock: bool = True) -> List[Dict[str, str]]:
        """列出系统当前所有可用串口，并标注描述信息。"""
        ports: List[Dict[str, str]] = []
        if HAS_PYSERIAL:
            try:
                for p in serial.tools.list_ports.comports():
                    ports.append(
                        {
                            "port": p.device,
                            "description": p.description or p.device,
                            "hwid": p.hwid or "",
                        }
                    )
            except Exception as exc:
                logger.warning("枚举串口失败: %s", exc)
        if include_mock:
            ports.append(
                {
                    "port": "MOCK",
                    "description": "虚拟 ESP32 串口 (离线测试/回环响应)",
                    "hwid": "MOCK_ESP32_UART",
                }
            )
        return ports

    @classmethod
    def auto_detect_port(cls) -> Optional[str]:
        """自动选择最可能连接了 ESP32 的串口号。"""
        ports = cls.list_ports(include_mock=False)
        if not ports:
            return None
        for item in ports:
            desc = (item["description"] + " " + item["hwid"]).lower()
            if any(k in desc for k in cls.ESP_USB_KEYWORDS):
                return item["port"]
        return ports[0]["port"]

    def register_log_callback(self, callback: Callable[[str], None]) -> None:
        if callback not in self._log_callbacks:
            self._log_callbacks.append(callback)

    def unregister_log_callback(self, callback: Callable[[str], None]) -> None:
        if callback in self._log_callbacks:
            self._log_callbacks.remove(callback)

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def active_port_name(self) -> str:
        if not self._is_open:
            return "未连接"
        if self._use_mock or self._ser is None:
            return "MOCK (虚拟串口)"
        return str(getattr(self._ser, "port", self._config.port))

    def open(self, config: SerialConfig, allow_mock_fallback: bool = True) -> str:
        """根据配置打开 ESP32 串口并启动后台日志监听线程。"""
        self.close()
        self._config = config

        if not config.enabled:
            logger.info("串口联动已禁用 (serial.enabled=False)。")
            return "DISABLED"

        port_target = (config.port or "AUTO").strip()
        if self._use_mock or port_target.upper() == "MOCK":
            self._use_mock = True
            self._is_open = True
            self._emit_line("[SYS] 已连接虚拟 ESP32 串口 (MOCK, 115200 8N1)")
            return "MOCK"

        if not HAS_PYSERIAL:
            if allow_mock_fallback:
                self._use_mock = True
                self._is_open = True
                self._emit_line("[SYS] 未安装 pyserial，已自动切换至虚拟串口 (MOCK)")
                return "MOCK"
            raise RuntimeError("未安装 pyserial，请运行 pip install pyserial")

        if port_target.upper() == "AUTO":
            detected = self.auto_detect_port()
            if not detected:
                if allow_mock_fallback:
                    logger.warning("未检测到物理串口，自动切换至虚拟 ESP32 串口 (MOCK)。")
                    self._use_mock = True
                    self._is_open = True
                    self._emit_line("[SYS] 未发现物理串口，已自动切换至虚拟串口 (MOCK)")
                    return "MOCK"
                raise RuntimeError("未检测到可用串口，请检查 ESP32 USB 连接或指定串口号。")
            port_target = detected

        try:
            ser = serial.Serial()
            ser.port = port_target
            ser.baudrate = int(config.baudrate)
            ser.bytesize = int(config.bytesize)
            ser.stopbits = float(config.stopbits)
            ser.parity = str(config.parity)
            ser.timeout = 0.05
            ser.write_timeout = 1.0
            # 避免打开串口时拉动 DTR/RTS 导致 ESP32 意外复位丢掉首条指令
            ser.dtr = False
            ser.rts = False
            ser.open()
            self._ser = ser
            self._use_mock = False
            self._is_open = True
            self._stop_reader.clear()
            self._reader_thread = threading.Thread(
                target=self._reader_loop,
                name=f"ESP32SerialReader-{port_target}",
                daemon=True,
            )
            self._reader_thread.start()
            self._emit_line(f"[SYS] 已打开物理串口 {port_target} @ {config.baudrate} bps")
            # 唤醒 esp_console 提示符，确保后续首条测试指令可靠接收
            try:
                time.sleep(0.15)
                self.clear_trigger_window()
                self._ser.write((config.line_ending or "\r\n").encode("utf-8"))
                self._ser.flush()
                self.wait_for_regex(r"esp32\w*>|Returned from app_main", timeout_s=1.2)
            except Exception:
                pass
            return port_target
        except Exception as exc:
            if allow_mock_fallback:
                logger.warning("打开串口 %s 失败 (%s)，回退至虚拟串口模式。", port_target, exc)
                self._use_mock = True
                self._is_open = True
                self._emit_line(f"[SYS] 物理串口 {port_target} 打开失败 ({exc})，已切换至虚拟串口 (MOCK)")
                return "MOCK"
            raise RuntimeError(f"无法打开串口 {port_target}: {exc}") from exc

    def _reader_loop(self) -> None:
        partial = b""
        while not self._stop_reader.is_set() and self._ser is not None:
            try:
                chunk = self._ser.read(256)
                if not chunk:
                    continue
                partial += chunk
                while b"\n" in partial:
                    raw_line, partial = partial.split(b"\n", 1)
                    text = raw_line.decode("utf-8", errors="replace").rstrip("\r")
                    self._emit_line(text)
            except Exception as exc:
                if not self._stop_reader.is_set():
                    logger.debug("串口读取异常: %s", exc)
                break

    def _emit_line(self, line: str) -> None:
        with self._line_event:
            self._line_buffer.append(line)
            self._recent_since_mark.append(line)
            self._line_event.notify_all()
        for cb in list(self._log_callbacks):
            try:
                cb(line)
            except Exception:
                pass

    def clear_trigger_window(self) -> None:
        """清空当前阶段的待匹配串口日志窗口，准备新阶段的触发检测。"""
        with self._line_event:
            self._recent_since_mark.clear()

    def reset_dut(self, boot_wait_s: float = 2.0) -> None:
        """使用 DTR/RTS 信号对 ESP32 执行硬件复位。"""
        if not self._is_open:
            return
        if self._use_mock or self._ser is None:
            self._emit_line("[TX-CTRL] 触发 ESP32 硬件复位 (DTR/RTS)")
            self._emit_line("ESP-ROM:esp32s3-20210327")
            self._emit_line("boot: ESP-IDF v5.x ready, waiting for test command...")
            time.sleep(min(boot_wait_s, 0.5))
            return

        try:
            self._emit_line("[TX-CTRL] 正在通过 DTR/RTS 复位 ESP32...")
            self.clear_trigger_window()
            self._ser.dtr = False
            self._ser.rts = True
            time.sleep(0.08)
            self._ser.rts = False
            if boot_wait_s > 0:
                matched = self.wait_for_regex(
                    r"esp32\w*>|Returned from app_main|ready",
                    timeout_s=boot_wait_s,
                )
                if matched is None:
                    time.sleep(0.2)
                else:
                    time.sleep(0.15)
        except Exception as exc:
            logger.warning("ESP32 硬件复位异常: %s", exc)

    def send_command(self, cmd: str) -> None:
        """
        向 ESP32 串口发送控制指令。
        支持以 ';' 分隔的多条复合指令（如 'freq 320; core 0 data 0; core 1 wait'），
        逐条下发并等待控制台响应就绪后再发下一条。
        """
        clean_cmd = (cmd or "").strip()
        if not clean_cmd or not self._is_open:
            return

        sub_cmds = [c.strip() for c in clean_cmd.split(";") if c.strip()]
        if not sub_cmds:
            return

        line_ending = self._config.line_ending or "\r\n"

        if self._use_mock or self._ser is None:
            for sub in sub_cmds:
                self._emit_line(f"[TX] {sub}")

            # 模拟 ESP32 固件收到指令后的串口响应输出
            def _simulate_rx() -> None:
                time.sleep(0.06)
                for sub in sub_cmds:
                    norm = " ".join(sub.split())
                    if norm.startswith("freq "):
                        parts = norm.split()
                        f_max = parts[1] if len(parts) > 1 else "240"
                        f_min = parts[2] if len(parts) > 2 else f_max
                        self._emit_line(
                            f"CPU frequency updated: max={f_max} MHz, min={f_min} MHz, current={f_max} MHz (idle state: wait)"
                        )
                    elif norm.startswith("core "):
                        parts = norm.split()
                        target = parts[1] if len(parts) > 1 else "all"
                        mode = parts[2] if len(parts) > 2 else "wait"
                        idle_v = parts[3] if len(parts) > 3 else "0"
                        act_v = parts[4] if len(parts) > 4 else "100"
                        if target in ("0", "all"):
                            self._emit_line(
                                f"Core 0 -> mode={mode}, active={act_v} ms, idle={idle_v} ms (idle enters wait)"
                            )
                        if target in ("1", "all"):
                            self._emit_line(
                                f"Core 1 -> mode={mode}, active={act_v} ms, idle={idle_v} ms (idle enters wait)"
                            )
                    elif norm.startswith("idle"):
                        self._emit_line("Core 0 timing updated -> mode=data, active=100 ms, idle=100 ms (idle enters wait)")
                    else:
                        self._emit_line(f"I (1024) power_test: recv cmd -> {sub}")
                        self._emit_line(f"[STAGE_START] mode switched: {sub} | status=READY")

            threading.Thread(target=_simulate_rx, daemon=True).start()
            return

        try:
            for idx, sub in enumerate(sub_cmds):
                payload = (sub + line_ending).encode("utf-8")
                with self._line_event:
                    prev_count = len(self._recent_since_mark)
                self._ser.write(payload)
                self._ser.flush()
                self._emit_line(f"[TX] {sub}")

                # 若还有后续子指令，等待当前子指令回显完成再发下一条，避免粘包或漏执行
                if idx < len(sub_cmds) - 1:
                    deadline = time.monotonic() + 0.8
                    prompt_re = re.compile(
                        r"esp32\w*>|CPU frequency updated|mode=(?:wait|data)|timing updated",
                        re.IGNORECASE,
                    )
                    with self._line_event:
                        while time.monotonic() < deadline:
                            new_lines = self._recent_since_mark[prev_count:]
                            if any(prompt_re.search(ln) for ln in new_lines):
                                break
                            self._line_event.wait(timeout=0.05)
                    time.sleep(0.05)
        except Exception as exc:
            logger.error("发送串口指令 '%s' 失败: %s", clean_cmd, exc)
            raise

    def wait_for_regex(
        self,
        pattern: str,
        timeout_s: float = 10.0,
        abort_event: Optional[threading.Event] = None,
    ) -> Optional[str]:
        """阻塞等待串口输出匹配正则表达式 pattern 的日志行；匹配成功返回该行，超时返回 None。"""
        if not pattern:
            return ""
        compiled = re.compile(pattern, re.IGNORECASE)
        deadline = time.monotonic() + max(0.1, timeout_s)

        with self._line_event:
            while True:
                if abort_event and abort_event.is_set():
                    return None
                for line in self._recent_since_mark:
                    if compiled.search(line):
                        return line
                remain = deadline - time.monotonic()
                if remain <= 0:
                    return None
                self._line_event.wait(timeout=min(0.1, remain))

    def check_regex_matched(self, pattern: str) -> bool:
        """非阻塞检查自上次 clear_trigger_window 以来是否已收到匹配 pattern 的串口日志。"""
        if not pattern:
            return False
        compiled = re.compile(pattern, re.IGNORECASE)
        with self._line_event:
            for line in self._recent_since_mark:
                if compiled.search(line):
                    return True
        return False

    def close(self) -> None:
        """关闭串口并停止后台监听线程。"""
        self._stop_reader.set()
        if self._reader_thread and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=1.0)
        self._reader_thread = None

        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None
        self._is_open = False
