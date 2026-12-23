# RetroBat Pause Menu

A simple pause menu for [RetroBat](https://www.retrobat.org/) on Windows. In any game, **hold SELECT (Back) for
2 seconds** or press **F10**. The game freezes while the menu is open.

![The pause menu](screenshot.png)

## Install

1. **[Download the pause menu (ZIP)](https://github.com/billyke2000s/Retrobat-pause-menu-/archive/refs/heads/main.zip)** and unzip it.
2. Put the folder **inside your RetroBat folder**, next to `emulationstation`, `emulators` and `roms`:
   ```
   RetroBat\
     emulationstation\
     emulators\
     roms\
     PauseMenu\        <- this folder (any name is fine)
       install.bat
       RetroPauseMenu.exe
   ```
   If unzipping gave you a folder inside a folder, use the inner one that holds `install.bat`.
3. Double-click **`install.bat`** once.

It then starts every time RetroBat opens. You don't need Python or anything else. If you move or rename the
folder, run `install.bat` again. To remove it, run `uninstall.bat`, then delete the folder.

**Windows may warn you** that the files are from an unknown publisher, because they aren't signed. Some antivirus
programs also flag home-made `.exe` files like this one. The full source is here, and you can build the `.exe`
yourself with `build.bat`. `install.bat` clears Windows' "downloaded from the internet" mark from
`RetroPauseMenu.exe` (only that file), so Windows doesn't stop RetroBat from starting it.

## What it does

- Shows the game, system, emulator and box art
- Shows each controller, its battery (`N/A` if wired or unknown) and which one is in use
- Save and load states, volume, aspect ratio, filters (CRT, scanlines...), restart and quit

| | Save / load | Aspect ratio | Filters |
|---|---|---|---|
| RetroArch systems | Yes, if the core supports it | Yes, keeps your place | Yes, instantly |
| PCSX2 | Yes, 10 slots | Yes, restarts the game | No |
| Dolphin | Yes, 10 slots | Yes, restarts the game | No |
| Other emulators | No, use the emulator's own | Most, restarts the game | Some, restarts the game |

When an emulator can't do something, the menu says so. **Save inside the game first** before using anything that
restarts it.

## Settings

Edit `config.json` with Notepad, then run `install.bat` again to apply it.

| Setting | Meaning |
|---|---|
| `open_buttons` | Buttons to hold, e.g. `["BACK"]` or `["LEFT_SHOULDER","RIGHT_SHOULDER","BACK"]` |
| `hold_ms` | How long to hold them, in milliseconds |
| `keyboard_key` | `F1` to `F24`, or `""` for none |
| `volume_step` | Volume change per press, in percent |

## What it changes in RetroBat

- Adds two small scripts in `emulationstation\.emulationstation\scripts` (`uninstall.bat` removes them).
- Adds four `global.retroarch.*` settings to `es_settings.cfg` and turns on PCSX2's local remote control (PINE).
  These are needed for save/load and filters. They stay after uninstalling. The originals are backed up next to
  the files as `*.bak-pausemenu`.

## If something doesn't work

- **"Not inside your RetroBat folder"**: move the folder as shown above and run `install.bat` again.
- **Save/load says RetroArch is not answering**: close the game and start it again.
- **Nothing opens**: check `RetroPauseMenu.log` in this folder. If there isn't one, your antivirus may have
  removed the `.exe`.

Made on RetroBat 8.3. Other versions haven't been tested.

How it works and how to change it: [ARCHITECTURE.md](ARCHITECTURE.md).
