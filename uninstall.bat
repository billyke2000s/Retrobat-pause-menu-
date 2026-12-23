@echo off
setlocal DisableDelayedExpansion
title RetroBat Pause Menu - uninstall
set "PM=%~dp0"
set "EXE=%PM%RetroPauseMenu.exe"
set "SCRIPTS=%PM%..\emulationstation\.emulationstation\scripts"
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-Process RetroPauseMenu -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $env:EXE } | Stop-Process -Force -ErrorAction SilentlyContinue"
if exist "%SCRIPTS%\start\pausemenu.bat" del "%SCRIPTS%\start\pausemenu.bat"
if exist "%SCRIPTS%\game-start\pausemenu-settings-wait.bat" del "%SCRIPTS%\game-start\pausemenu-settings-wait.bat"
echo.
echo  Removed. The pause menu no longer starts with RetroBat. You can delete this folder now.
echo  Your games and saves were not touched.
echo.
if not defined PAUSEMENU_NOPAUSE pause
exit /b 0
