@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo 正在创建独立 Python 环境……
    python -m venv .venv
    if errorlevel 1 goto :error
)

".venv\Scripts\python.exe" -c "import requests, bs4" 2>nul
if errorlevel 1 (
    echo 正在安装依赖……
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto :error
)

".venv\Scripts\python.exe" download_novel.py %*
if errorlevel 1 goto :error

echo.
echo 下载完成。
pause
exit /b 0

:error
echo.
echo 运行失败，请查看上方错误信息。
pause
exit /b 1
