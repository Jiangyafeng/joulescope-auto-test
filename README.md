# Joulescope JS220 - ESP32 自动化功耗测试平台

面向 **Joulescope JS220** 与 **ESP32 / 嵌入式 MCU** 的 Python 自动化功耗测试平台，支持 **桌面可视化 GUI + 命令行 CLI 双模式**。

---

## 1. 核心特性

1. **自动识别 Joulescope 型号及序列号**
   - 自动扫描连接的 `JS220` / `JS110` 设备，提取型号、设备序列号 (`SN`)、硬件版本、固件版本及驱动版本。
   - 内置 **模拟设备模式 (`MockJS220`)**，在未连接实体仪器时也可完整演练多阶段测试、实时波形与报表生成。
2. **灵活配置采样时长与采样模式**
   - 支持 **高速连续流模式 (`stream`)**：可选 `2 MHz` ~ `1 kHz` 硬件采样率，并支持配置 CSV 降采样存储频率（兼顾脉冲极值捕获与合理的 CSV 文件体积）。
   - 支持 **硬件片上统计模式 (`statistics`)**：直接利用 JS220 片上计算引擎上报统计流。
   - 支持配置电流量程（`auto`, `10 A`, `2 A`, `180 mA`, `18 mA`, `1.8 mA`, `180 µA`, `18 µA`）与电压量程（`15 V`, `5 V`）。
3. **自由新建空工程与灵活编排测试阶段**
   - 支持一键 **新建空工程**，自定义工程名称、固件版本、测试轮数，并可选直接保存到 `configs/` 目录供后续快速切换。
   - 支持从 `configs/` 动态加载所有 YAML 测试工程，或导入/另存为外部 YAML/TXT 配置。
   - 支持进入阶段时自动通过串口向被测设备下发单条或 `;` 分隔的多条复合指令。
   - 支持 **立即触发 (`immediate`)**、**串口日志正则触发 (`uart_regex`)**、**JS220 GPI 电平触发 (`gpi_high`/`gpi_low`)** 切分阶段开始与结束，以及稳定等待时间 (`settle_time_s`)。
4. **自动计算完整功耗与能耗指标**
   - 自动计算每个阶段的：**平均电流 (mA)**、**最大电流 (mA)**、**最小电流 (mA)**、**标准差 (mA)**、**P95 / P99 电流 (mA)**、**平均电压 (V)**、**平均功率 (mW)**、**峰值功率 (mW)**、**累计电荷量 (mC / mAh)**、**累计能耗 (mJ / mWh)**。
   - 支持与参考预期电流对比，自动计算偏差百分比 (`%`) 并标记 `PASS` / `WARN`。
5. **保存官方 `.jls` 波形、CSV 原始数据、PNG 电流曲线图与 Excel 汇总报告**
   - **默认开启同步录制官方 `.jls` (JLS v2) 原始波形**：同时生成带阶段标记的全流程文件（`full_session_waveform.jls`）与按阶段拆分的独立文件（`jls/roundXX_stageXX_*.jls`），测试完成后可直接用官方 **Joulescope** 软件打开缩放查看电流细节；界面顶部支持一键开关，命令行支持 `--jls` / `--no-jls`。
   - 按阶段保存独立 CSV 时序文件（`raw_csv/roundXX_stageXX_*.csv`）及全流程合并 CSV（`full_raw_samples.csv`）。
   - 自动绘制每个阶段的电流曲线图（`plots/*.png`）与全阶段着色总览图（`session_overview.png`）。
   - 自动生成包含 **4 个工作表** 的 Excel 报告：
     - `1_测试概览与设备配置`
     - `2_分阶段汇总统计`（内嵌阶段总览曲线图）
     - `3_多轮测试明细`
     - `4_多固件版本对比`（内嵌多固件对比分组柱状图）
6. **支持多轮测试与不同固件版本对比**
   - 支持设置任意测试轮数 (`Rounds`)，自动聚合计算多轮均值、轮间极值与轮间标准差。
   - 支持一键导入或扫描多个固件版本（如 `v1.0.0_baseline` vs `v2.0.0_lowpower`）的测试会话，自动以基准固件计算各阶段电流差值 `\Delta mA`、变化率 `\Delta %` 及能耗变化率。

---

## 2. 环境安装

建议使用 **64 位 Python 3.9 ~ 3.12**：

```powershell
git clone https://github.com/Jiangyafeng/joulescope-auto-test.git
cd joulescope-auto-test
pip install -r requirements.txt
```

> 说明：GUI 优先加载 PySide6 + PyQtGraph；若环境未安装 PySide6，会自动无缝回退到 Python 内置 Tkinter 原生桌面界面。

---

## 3. 快速使用指南

### 方式一：启动桌面可视化 GUI

Windows 可双击运行 `run_gui.bat`，或在终端执行：

```powershell
python main.py
```

在 GUI 界面中您可以：
- 点击顶部 **扫描 JS220** 识别设备型号与序列号（无实体硬件时可勾选 **模拟设备模式**）；
- 选择采样模式、硬件采样率、量程与串口号；
- 在左侧 **测试工程** 下拉框中切换 `configs/` 下的工程，或点击 **`+ 新建空工程`** 手动从零搭建自定义测试流程；
- 双击阶段表格单元格可直接原地编辑，或使用按钮进行增删、复制、上移/下移与清空；
- 点击底部 **▶ 开始自动化测试** 实时查看分阶段电流曲线与串口日志；
- 在右下角 **3. 多轮汇总与不同固件版本对比** 页签中选择不同固件版本的历史结果，一键导出多固件对比 Excel 报告。

### 方式二：命令行 CLI 自动化运行

1. **查看已连接的 Joulescope 设备与串口**：
   ```powershell
   python main.py devices
   ```

2. **执行多轮分阶段自动化测试**：
   ```powershell
   # 连接真实 JS220 与被测板运行 2 轮测试
   python main.py run --config configs/default_esp32_test.yaml --firmware v1.0.0_baseline --rounds 2

   # 使用频率扫描示例配置运行
   python main.py run --config configs/example_freq_sweep.yaml --firmware v1.0.0_sweep --rounds 1

   # 无硬件环境下使用模拟设备运行并生成完整报表
   python main.py run --config configs/default_esp32_test.yaml --firmware v1.0.0_baseline --rounds 2 --duration 1.0 --mock
   python main.py run --config configs/default_esp32_test.yaml --firmware v2.0.0_lowpower --rounds 2 --duration 1.0 --mock
   ```

3. **生成多固件版本对比 Excel 报告**：
   ```powershell
   # 自动扫描 results 目录下所有测试会话并生成对比 Excel
   python main.py compare --output results/ESP32_多固件版本对比汇总报告.xlsx

   # 或指定特定的两个固件版本会话进行对比
   python main.py compare --sessions results/<session_a> results/<session_b> --output results/fw_compare.xlsx
   ```

---

## 4. License

本项目基于 [MIT License](LICENSE) 开源。
