@echo off
setlocal
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_workbuddy.ps1" %*
exit /b %ERRORLEVEL%
