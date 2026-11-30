@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 Joulescope JS220 ESP32 自动化功耗测试平台 (GUI)...
python main.py gui
if errorlevel 1 (
    echo.
    echo 启动失败，请检查是否已安装 Python 依赖: pip install -r requirements.txt
    pause
)
