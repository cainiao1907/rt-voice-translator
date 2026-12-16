@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [错误] 未找到虚拟环境：%PY%
    echo 请先在项目目录执行：
    echo     py -3.11 -m venv .venv
    echo     .venv\Scripts\python.exe -m pip install -r requirements.txt
    pause
    exit /b 1
)

if not exist "%~dp0webui\index.html" (
    echo [错误] 缺少前端文件：%~dp0webui\index.html
    pause
    exit /b 1
)

echo 正在启动本地 Web 界面，浏览器将自动打开 ...
echo 关闭本窗口即可停止服务。
echo.

"%PY%" "%~dp0web_server.py" --open
if errorlevel 1 pause

endlocal
exit /b 0
