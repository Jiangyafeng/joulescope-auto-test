@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ======================================================================
echo   Joulescope JS220 ESP32 自动化测试平台 - CLI 多轮与多固件对比演示
echo ======================================================================
echo.
echo [步骤 1] 扫描连接的 Joulescope 设备与串口...
python main.py devices --mock

echo.
echo [步骤 2] 执行基线固件 (v1.0.0_baseline) 2轮分阶段测试...
python main.py run --config configs/default_esp32_test.yaml --firmware v1.0.0_baseline --rounds 2 --duration 1.0 --mock

echo.
echo [步骤 3] 执行低功耗优化固件 (v2.0.0_lowpower) 2轮分阶段测试...
python main.py run --config configs/default_esp32_test.yaml --firmware v2.0.0_lowpower --rounds 2 --duration 1.0 --mock

echo.
echo [步骤 4] 自动合并生成多固件版本对比 Excel 报告...
python main.py compare --output results/ESP32_多固件版本对比汇总报告.xlsx

echo.
echo 全部演示完成！请查看 results 目录下的 CSV 原始数据、PNG 曲线图和 Excel 报告。
pause
