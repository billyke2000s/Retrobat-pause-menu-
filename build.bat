@echo off
setlocal
rem For developers: rebuilds RetroPauseMenu.exe. Needs Python 3.10+. Uses its own .venv folder,
rem so your other Python projects are not changed.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" py -3 -m venv .venv || goto fail
".venv\Scripts\python.exe" -m pip install -r requirements.txt pyinstaller==6.22.3 || goto fail
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --onefile --noconsole --name RetroPauseMenu --distpath . --workpath build --specpath build pausemenu.py || goto fail
echo.
echo Built RetroPauseMenu.exe. Run install.bat to use it.
if not defined PAUSEMENU_NOPAUSE pause
exit /b 0
:fail
echo.
echo BUILD FAILED - see the messages above. If the menu is running, run uninstall.bat first.
if not defined PAUSEMENU_NOPAUSE pause
exit /b 1
