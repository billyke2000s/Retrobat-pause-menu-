# How it works

`pausemenu.py` is the whole menu; `retrobat_pads.py` reads non-Xbox pads through RetroBat's own `SDL2.dll` and
`es_input.cfg`. All paths are worked out from the folder the program is in: its parent must be the RetroBat folder.
Only one copy runs per folder, and it only reacts to games started by that RetroBat.

## Start-up
`install.bat` writes two scripts under `emulationstation\.emulationstation\scripts`:
- `start\pausemenu.bat`: RetroBat runs this folder when it opens.
- `game-start\pausemenu-settings-wait.bat`: RetroBat waits for scripts ending in `-wait`. It runs
  `RetroPauseMenu.exe --restore-settings`, which puts back menu choices RetroBat dropped, and restarts the menu if
  it isn't running.

## Settings
RetroBat rewrites `es_settings.cfg` from memory and can drop keys it didn't load, so the menu keeps its choices in
`es_overrides.json` and puts them back. If the user changes one in RetroBat, RetroBat's value wins.
RetroBat copies every `global.retroarch.<option>` into `retroarch.cfg` at launch. The menu uses that for
`network_cmd_enable` (remote control), `state_slot`, `savestate_auto_index` and `video_shader_enable`.

## Features
- **RetroArch save/load**: network commands on UDP 55355. If a save lands in another slot, it is moved to the chosen
  slot and anything it overwrote is restored.
- **PCSX2**: PINE on port 28011, read by PCSX2 when a game starts.
- **Dolphin**: the hotkeys RetroBat binds (F2 save, F4 load, F7/F6 slot up/down); the slot is read back from `QT.ini`.
- **Aspect ratio**: RetroBat's per-game `system["game.ext"].ratio` setting, then a relaunch through RetroBat.
- **Filters**: RetroBat's shader sets. RetroArch switches live with `SET_SHADER`; other emulators restart.

## Develop
- Logic tests, any OS: `pip install -r requirements.txt`, then `python test_pausemenu.py`. Some tests need the folder
  to be inside a real RetroBat and are skipped otherwise.
- Build: `build.bat` (makes its own `.venv`).
- GitHub Actions builds on Windows and runs `tests/windows_install_test.ps1`, which installs into a pretend RetroBat
  and opens the menu over a pretend game. The `.exe` in the repo is that build: after changing the code, download the
  `RetroPauseMenu` artifact from the run and commit its `.exe`.
