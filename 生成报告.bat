@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在打开 火点监测日报 图形界面 ...
if exist "火点监测日报.exe" (
    start "" "火点监测日报.exe"
) else (
    echo [提示] 未找到 exe，改用源码运行（需 Python 环境）...
    set PY="C:\Users\Administrator\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
    if not exist %PY% (set PY=python)
    %PY% ui.py
)
pause
