@echo off
setlocal DisableDelayedExpansion
title RetroBat Pause Menu - install
rem Makes the pause menu start every time RetroBat opens.
rem This folder must sit inside the RetroBat folder. Safe to run again (after an update or a move).

set "PM=%~dp0"
set "PM=%PM:~0,-1%"
for %%I in ("%PM%") do set "NAME=%%~nxI"
for %%I in ("%PM%\..") do set "RB=%%~fI"
set "EXE=%PM%\RetroPauseMenu.exe"
set "SCRIPTS=%RB%\emulationstation\.emulationstation\scripts"
set "START=%SCRIPTS%\start\pausemenu.bat"
set "GAME=%SCRIPTS%\game-start\pausemenu-settings-wait.bat"

if not exist "%RB%\emulationstation\emulatorLauncher.exe" goto wrongplace
if not exist "%EXE%" goto noexe

rem Stop a running copy from this folder, and clear the "downloaded from the internet" mark on this one
rem program, because Windows would otherwise stop RetroBat from starting it.
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-Process RetroPauseMenu -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $env:EXE } | Stop-Process -Force -ErrorAction SilentlyContinue; Unblock-File -LiteralPath $env:EXE"

if not exist "%SCRIPTS%\start" mkdir "%SCRIPTS%\start"
if not exist "%SCRIPTS%\game-start" mkdir "%SCRIPTS%\game-start"

rem 1) RetroBat runs everything in scripts\start when it opens.
> "%START%" echo @echo off
>>"%START%" echo rem Starts the pause menu with RetroBat. Made by install.bat in the pause menu folder.
>>"%START%" echo set "PM=%%~dp0..\..\..\..\%NAME%"
>>"%START%" echo if exist "%%PM%%\RetroPauseMenu.exe" start "" "%%PM%%\RetroPauseMenu.exe"
>>"%START%" echo exit /b 0

rem 2) RetroBat waits for scripts ending in -wait before each game: puts back filter/aspect choices.
> "%GAME%" echo @echo off
>>"%GAME%" echo rem Puts back the pause menu's per-game choices before a game starts. Made by install.bat.
>>"%GAME%" echo set "PM=%%~dp0..\..\..\..\%NAME%"
>>"%GAME%" echo if exist "%%PM%%\RetroPauseMenu.exe" "%%PM%%\RetroPauseMenu.exe" --restore-settings
>>"%GAME%" echo exit /b 0
findstr /c:"RetroPauseMenu.exe" "%START%" >nul 2>&1 || goto nowrite
findstr /c:"--restore-settings" "%GAME%" >nul 2>&1 || goto nowrite

start "" "%EXE%"
echo.
echo  Installed. The pause menu is running now, and will start every time RetroBat opens.
echo.
echo  In a game: hold SELECT (Back) for 2 seconds, or press F10.
echo  If a game is open right now, close it and start it again first.
echo.
call :wait
exit /b 0

:wrongplace
echo.
echo  This folder is not inside your RetroBat folder, so nothing was installed.
echo.
echo  It is here now:  "%PM%"
echo  It should be:    ...\RetroBat\PauseMenu\install.bat
echo  (next to the "emulationstation", "emulators" and "roms" folders)
echo.
call :wait
exit /b 1

:noexe
echo.
echo  RetroPauseMenu.exe is missing from this folder, so nothing was installed.
echo  Your antivirus may have removed it, or the download was incomplete.
echo  Download the folder again, or make the file yourself with build.bat (needs Python).
echo.
call :wait
exit /b 1

:nowrite
echo.
echo  Could not write to: "%SCRIPTS%"
echo  Move RetroBat out of protected folders such as Program Files, then try again.
echo.
call :wait
exit /b 1

:wait
if not defined PAUSEMENU_NOPAUSE pause
exit /b 0
