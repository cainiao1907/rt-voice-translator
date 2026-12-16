@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"

rem 用 pythonw.exe 启动：这是无控制台的解释器，不会弹出黑框
set "PYW=%~dp0.venv\Scripts\pythonw.exe"

if not exist "%PYW%" (
    echo ============================================================
    echo  [错误] 未找到虚拟环境：%PYW%
    echo.
    echo  请先在项目目录执行：
    echo      py -3.11 -m venv .venv
    echo      .venv\Scripts\python.exe -m pip install -r requirements.txt
    echo ============================================================
    pause
    exit /b 1
)

rem start 让 bat 立刻退出，控制台窗口不会驻留
start "" "%PYW%" "%~dp0app_gui.py"

endlocal
exit /b 0
