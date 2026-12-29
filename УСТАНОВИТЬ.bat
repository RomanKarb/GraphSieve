@echo off
rem SPDX-License-Identifier: GPL-3.0-only
chcp 65001 >nul
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start-admin.ps1" -ProjectRoot "%~dp0." -InstallOnly
exit /b %errorlevel%
