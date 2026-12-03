@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem UPX 压缩目录（可选，留空则不启用；下载 https://github.com/upx/upx/releases 解压后填路径）
set "UPX_DIR=..\_scratch\upx\upx-5.2.1-win64"
set "UPX_ARG="
if exist "%UPX_DIR%\upx.exe" set "UPX_ARG=--upx-dir %UPX_DIR%"

echo [1/2] Rebuilding 火点监测日报.exe (GUI: native window + tray) ...
pyinstaller build_gui.spec --noconfirm --clean %UPX_ARG%
if errorlevel 1 goto :fail

echo.
echo [2/2] Rebuilding 火点监测日报CLI.exe (command line) ...
pyinstaller build_cli.spec --noconfirm --clean %UPX_ARG%
if errorlevel 1 goto :fail

echo.
echo Done.
echo   GUI  : %cd%\dist\火点监测日报.exe       (原生窗口，可收进托盘)
echo   CLI  : %cd%\dist\火点监测日报CLI.exe   (命令行版)
pause
exit /b 0

:fail
echo.
echo Build failed, see output above.
pause
exit /b 1
