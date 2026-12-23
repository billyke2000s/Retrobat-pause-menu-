#!/usr/bin/env python3
"""
RetroPauseMenu - a simple couch pause menu for RetroBat (Windows).

Open it during any game by holding SELECT (Back) for 2 seconds, or pressing F10.
While it is open the running emulator is frozen.

Shows: what is playing, controllers (battery or N/A, and which one is in use),
volume, save/load state, aspect ratio, restart and quit. Features an emulator
cannot do are shown as "<Emulator> does not support ...".
"""
from __future__ import annotations

import glob
import html
import json
import logging
import logging.handlers
import os
import queue
import re
import socket
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import PureWindowsPath, Path

from retrobat_pads import RetroBatPads

APP_NAME = "RetroPauseMenu"
IS_WINDOWS = sys.platform == "win32"
BASE_DIR = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent)
if BASE_DIR.name.casefold() == "dist" and (BASE_DIR.parent / "pausemenu.py").is_file():
    BASE_DIR = BASE_DIR.parent

DEFAULT_CONFIG = {
    "open_buttons": ["BACK"],     # XInput button names that must be held (and nothing else)
    "hold_ms": 2000,              # how long to hold them
    "keyboard_key": "F10",        # keyboard key that also opens the menu ("" to disable)
    "retroarch_port": 55355,      # RetroArch network command port
    "volume_step": 5,             # percent per left/right press
    "retrobat_root": "",          # leave empty to detect automatically
    "never_suspend": [],          # process names that must never be frozen
}

log = logging.getLogger(APP_NAME)


def load_config(path: Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(path, encoding="utf-8") as fh:
            user = json.load(fh)
        for key, value in user.items():
            if key in cfg:
                cfg[key] = value
            else:
                log.warning("Unknown config key ignored: %s", key)
    except FileNotFoundError:
        log.info("No config.json found, using defaults")
    except Exception as exc:  # broken JSON must not stop the menu
        log.error("config.json unreadable (%s), using defaults", exc)
    return cfg


# --------------------------------------------------------------------------
# Pure logic (no Windows needed - unit tested)
# --------------------------------------------------------------------------
BUTTONS = {
    "DPAD_UP": 0x0001, "DPAD_DOWN": 0x0002, "DPAD_LEFT": 0x0004, "DPAD_RIGHT": 0x0008,
    "START": 0x0010, "BACK": 0x0020, "LEFT_THUMB": 0x0040, "RIGHT_THUMB": 0x0080,
    "LEFT_SHOULDER": 0x0100, "RIGHT_SHOULDER": 0x0200,
    "A": 0x1000, "B": 0x2000, "X": 0x4000, "Y": 0x8000,
}
ALL_BUTTONS = 0
for _v in BUTTONS.values():
    ALL_BUTTONS |= _v


def combo_mask(names) -> int:
    mask = 0
    for name in names:
        key = str(name).upper()
        if key not in BUTTONS:
            raise ValueError(f"Unknown button name in config: {name}")
        mask |= BUTTONS[key]
    if mask == 0:
        raise ValueError("open_buttons must name at least one button")
    return mask


class HoldDetector:
    """Fires once when exactly the combo is held for hold_ms on any one pad."""

    def __init__(self, mask: int, hold_ms: int):
        self.mask = mask
        self.hold_s = hold_ms / 1000.0
        self.start: dict[int, float] = {}
        self.fired: set[int] = set()

    def update(self, pads: dict[int, int], now: float) -> bool:
        hit = False
        for idx, buttons in pads.items():
            if (buttons & ALL_BUTTONS) != self.mask:
                self.start.pop(idx, None)
                self.fired.discard(idx)
                continue
            t0 = self.start.setdefault(idx, now)
            if idx not in self.fired and now - t0 >= self.hold_s:
                self.fired.add(idx)
                hit = True
        for idx in list(self.start):
            if idx not in pads:
                self.start.pop(idx, None)
                self.fired.discard(idx)
        return hit


BATTERY_DISCONNECTED, BATTERY_WIRED, BATTERY_UNKNOWN = 0x00, 0x01, 0xFF
BATTERY_LEVELS = ("Empty", "Low", "Medium", "Full")


def battery_text(btype, level) -> str:
    """'N/A' whenever a real battery level is not available."""
    if btype is None or btype in (BATTERY_DISCONNECTED, BATTERY_WIRED, BATTERY_UNKNOWN):
        return "N/A"
    if isinstance(level, int) and 0 <= level < len(BATTERY_LEVELS):
        return BATTERY_LEVELS[level]
    return "N/A"


LAUNCHER_FLAGS = {"-system", "-emulator", "-core", "-rom", "-gameinfo"}
_FLAG_RX = re.compile(r"^-[A-Za-z]")


def parse_launcher_args(argv) -> dict:
    """Reads emulatorLauncher.exe's command line. Empty values (e.g. '-core  -rom') are allowed."""
    out = {}
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok.lower() in LAUNCHER_FLAGS:
            val = ""
            if i + 1 < len(argv) and not _FLAG_RX.match(argv[i + 1]):
                val = argv[i + 1]
                i += 1
            out[tok.lower()[1:]] = val
        i += 1
    return out


def clean_title(rom_path: str) -> str:
    stem = PureWindowsPath(rom_path).stem if rom_path else ""
    title = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", stem).strip(" -_")
    return title or stem or "Unknown game"


def read_game_info(gameinfo_path: str, rom_path: str) -> dict:
    """Name and box-art path from the game.xml RetroBat writes for each launch."""
    info = {"name": None, "image": None}
    if not gameinfo_path:
        return info
    try:
        root = ET.parse(gameinfo_path).getroot()
    except Exception as exc:
        log.info("game info not readable (%s)", exc)
        return info
    game = root if root.tag == "game" else root.find(".//game")
    if game is None:
        game = root
    name = (game.findtext("name") or "").strip()
    if name:
        info["name"] = name
    rom_dir = os.path.dirname(rom_path) if rom_path else ""
    for tag in ("thumbnail", "image", "boxart", "marquee"):
        value = (game.findtext(tag) or "").strip()
        if not value:
            continue
        cand = value
        if value.startswith(("./", ".\\")) and rom_dir:
            cand = os.path.join(rom_dir, value[2:])
        elif not os.path.isabs(value) and rom_dir:
            cand = os.path.join(rom_dir, value)
        if os.path.isfile(cand):
            info["image"] = cand
            break
    return info


_FULLNAMES: dict[str, str] = {}


def system_fullname(retrobat_root: str, system: str) -> str:
    if not _FULLNAMES and retrobat_root:
        cfg = os.path.join(retrobat_root, "emulationstation", ".emulationstation", "es_systems.cfg")
        try:
            for s in ET.parse(cfg).getroot().iter("system"):
                _FULLNAMES[(s.findtext("name") or "").strip()] = (s.findtext("fullname") or "").strip()
        except Exception as exc:
            log.info("es_systems.cfg not readable (%s)", exc)
    return _FULLNAMES.get(system) or (system or "").upper()


_STATE_RX = re.compile(r"\.state(\d*)$", re.I)


def find_state_files(saves_dir: str, rom_base: str) -> list:
    """RetroArch save states for one game: list of (path, slot, mtime)."""
    out = []
    if not saves_dir or not rom_base or not os.path.isdir(saves_dir):
        return out
    pattern = os.path.join(glob.escape(saves_dir), "**", glob.escape(rom_base) + ".state*")
    for path in glob.glob(pattern, recursive=True):
        m = _STATE_RX.search(path)
        if not m:            # thumbnails (.png) and .state.auto are skipped
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        out.append((path, int(m.group(1)) if m.group(1) else 0, mtime))
    return out


def newest_state(files):
    return max(files, key=lambda f: f[2]) if files else None


def changed_states(before: list, after: list) -> list:
    old = {p: mt for p, _, mt in before}
    return [f for f in after if f[0] not in old or f[2] > old[f[0]]]


EMULATOR_NAMES = {
    "dolphin": "Dolphin", "dolphin-triforce": "Dolphin", "pcsx2": "PCSX2", "pcsx2-16": "PCSX2",
    "duckstation": "DuckStation", "ppsspp": "PPSSPP", "flycast": "Flycast", "redream": "Redream",
    "xemu": "xemu", "xemu-chihiro": "xemu", "chihiro": "xemu", "cxbx": "Cxbx-Reloaded",
    "rpcs3": "RPCS3", "demul": "Demul", "cemu": "Cemu", "eden": "Eden", "citron": "Citron",
    "sudachi": "Sudachi", "ryujinx": "Ryujinx", "yuzu": "yuzu", "vita3k": "Vita3K",
    "solarus": "Solarus", "xash3d": "Xash3D", "rtcw": "RTCW", "sonicmania": "Sonic Mania",
    "sonicretro": "Sonic Retro", "sonicretrocd": "Sonic CD", "cgenius": "Commander Genius",
    "mame64": "MAME", "hypseus": "Hypseus", "vpinball": "Visual Pinball", "supermodel": "Supermodel",
    "m2emulator": "Model 2 Emulator", "teknoparrot": "TeknoParrot", "xenia": "Xenia",
    "xenia-canary": "Xenia Canary", "shadps4": "shadPS4", "azahar": "Azahar", "citra": "Citra",
    "lime3ds": "Lime3DS", "melonds": "melonDS", "mednafen": "Mednafen", "fbneo": "FinalBurn Neo",
}
RETROARCH_IDS = {"libretro", "angle", "retroarch"}
# Emulators with no save-state feature at all.
NO_SAVE_STATES = {
    "cemu", "eden", "citron", "sudachi", "ryujinx", "yuzu", "vita3k", "xenia", "xenia-canary",
    "shadps4", "cxbx", "teknoparrot", "solarus", "xash3d", "rtcw", "sonicmania", "sonicretro",
    "sonicretrocd", "cgenius",
}


def emulator_name(emulator: str, core: str = "") -> str:
    e = (emulator or "").lower()
    if e in RETROARCH_IDS:
        return "RetroArch" + (f" ({core})" if core else "")
    return EMULATOR_NAMES.get(e, emulator or "Unknown emulator")


STANDALONE_STATES = {"pcsx2", "dolphin", "dolphin-triforce"}
# Emulators that have save states of their own, but nothing the menu can drive from outside.
STATES_OWN_MENU = {"xemu": "xemu saves only from its own Machine > Snapshots menu.",
                   "xemu-chihiro": "xemu saves only from its own Machine > Snapshots menu.",
                   "chihiro": "xemu saves only from its own Machine > Snapshots menu."}


def save_support(emulator: str) -> str:
    """'retroarch', 'standalone' (PCSX2 / Dolphin), or 'none' (not possible from this menu)."""
    e = (emulator or "").lower()
    if e in RETROARCH_IDS:
        return "retroarch"
    if e in STANDALONE_STATES:
        return "standalone"
    return "none"


def feature_message(feature: str, emulator: str, core: str = "") -> str:
    name = emulator_name(emulator, core)
    if feature in ("save", "load"):
        e = (emulator or "").lower()
        if e in STATES_OWN_MENU:
            return STATES_OWN_MENU[e]
        if e in NO_SAVE_STATES:
            return f"{name} does not support save states."
        return f"{name} can't save or load states from this menu."
    if feature == "aspect":
        return f"{name} does not support changing the aspect ratio."
    if feature == "filters":
        return f"{name} does not support filters."
    return ""


class RetroArch:
    """RetroArch network commands over UDP (network_cmd_enable must be true)."""

    def __init__(self, port: int, host: str = "127.0.0.1"):
        self.addr = (host, int(port))

    def send(self, cmd: str) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(cmd.encode("utf-8"), self.addr)

    def query(self, cmd: str, timeout: float = 1.0):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(cmd.encode("utf-8"), self.addr)
            try:
                data, _ = s.recvfrom(4096)
            except (socket.timeout, ConnectionResetError, OSError):
                return None
            return data.decode("utf-8", "replace").strip()


RA_OFF = "RetroArch is not answering (remote control off). Close the game and start it again."


def read_cfg_value(path: str, key: str):
    """Value of `key = "value"` in a RetroArch-style config, or None."""
    rx = re.compile(r'^\s*' + re.escape(key) + r'\s*=\s*"?([^"\r\n]*)"?\s*$')
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = rx.match(line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return None


def list_saves(saves_dir: str, rom_base: str) -> list:
    """Save states newest first: dicts with slot, path, mtime, thumb (screenshot or None)."""
    out = []
    for path, slot, mtime in find_state_files(saves_dir, rom_base):
        thumb = path + ".png"
        out.append({"slot": slot, "path": path, "mtime": mtime,
                    "thumb": thumb if os.path.isfile(thumb) else None})
    out.sort(key=lambda s: s["mtime"], reverse=True)
    return out


def next_free_slot(saves: list) -> int:
    return max((s["slot"] for s in saves), default=-1) + 1


def format_when(mtime: float, now: float = None) -> str:
    now = time.time() if now is None else now
    t, n = time.localtime(mtime), time.localtime(now)
    hm = time.strftime("%H:%M", t)
    if t.tm_year == n.tm_year and t.tm_yday == n.tm_yday:
        return f"Today {hm}"
    if time.localtime(now - 86400).tm_yday == t.tm_yday and now - mtime < 2 * 86400:
        return f"Yesterday {hm}"
    return f"{t.tm_mday} {time.strftime('%b', t)} {hm}"


def slot_steps(current: int, target: int):
    diff = target - current
    return ("STATE_SLOT_PLUS" if diff >= 0 else "STATE_SLOT_MINUS", abs(diff))


# RetroBat writes any es_settings key "global.retroarch.<option>" into retroarch.cfg at every
# launch, after its own settings (LibRetro.Generator.cs "Custom overrides"). These make every
# RetroArch game start on slot 0 and stop RetroArch picking slots by itself.
RA_LAUNCH_SETTINGS = {"global.retroarch.video_shader_enable": "true",   # live filters stay on (see Filters)
                      "global.retroarch.network_cmd_enable": "true",   # remote control: save/load/restart
                      "global.retroarch.state_slot": "0",
                      "global.retroarch.savestate_auto_index": "false"}


def core_supports_states(retrobat_root: str, core: str):
    """True/False from RetroArch's core info file (savestate = "..."), None if unknown."""
    if not retrobat_root or not core:
        return None
    info = os.path.join(retrobat_root, "emulators", "retroarch", "info", f"{core}_libretro.info")
    v = read_cfg_value(info, "savestate")
    return None if v is None else v.strip().lower() == "true"


_ANY_STATE_RX = re.compile(r"^(?P<base>.+)\.state(?P<num>\d*|\.auto)$", re.I)


def state_suffix(slot: int) -> str:
    """RetroArch file suffix: slot 0 -> .state, n -> .staten, -1 (Auto) -> .state.auto"""
    return ".state.auto" if slot < 0 else (".state" if slot == 0 else f".state{slot}")


def parse_state_name(path: str):
    """(content base name, slot) for a RetroArch state file, or None (thumbnails etc.)."""
    m = _ANY_STATE_RX.match(os.path.basename(path))
    if not m:
        return None
    num = m.group("num")
    return m.group("base"), (-1 if num.lower() == ".auto" else int(num) if num else 0)


def snapshot_states(dirs) -> dict:
    """All RetroArch state files (not thumbnails) under the given folders: path -> (mtime_ns, size)."""
    snap = {}
    for d in dirs:
        if not d or not os.path.isdir(d):
            continue
        for path in glob.glob(os.path.join(glob.escape(d), "**", "*.state*"), recursive=True):
            if parse_state_name(path) is None:
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            snap[path] = (st.st_mtime_ns, st.st_size)
    return snap


def state_dirs(ra, saves_dir: str) -> list:
    """Where RetroArch writes states: what it reports, plus RetroBat's saves/<system> folder."""
    dirs = []
    reply = ra.query("GET_CONFIG_PARAM savestate_directory", timeout=1.0) if ra else None
    if reply and reply.startswith("GET_CONFIG_PARAM savestate_directory "):
        d = reply[len("GET_CONFIG_PARAM savestate_directory "):].strip()
        if d and d.lower() not in ("unsupported", "false") and os.path.isdir(d):
            dirs.append(d)
    if saves_dir and not any(os.path.normcase(os.path.abspath(d)).startswith(
            os.path.normcase(os.path.abspath(saves_dir))) for d in dirs):
        dirs.append(saves_dir)
    return dirs


def _backup_game_states(dirs, rom_base: str, backup_dir: str) -> dict:
    """Copies this game's existing state files (+ thumbnails) aside. Returns original path -> copy."""
    import shutil
    copies = {}
    os.makedirs(backup_dir, exist_ok=True)
    for d in dirs:
        if not d or not os.path.isdir(d):
            continue
        for path in glob.glob(os.path.join(glob.escape(d), "**", glob.escape(rom_base) + ".state*"), recursive=True):
            dst = os.path.join(backup_dir, f"{len(copies)}_{os.path.basename(path)}")
            try:
                shutil.copy2(path, dst)
                copies[os.path.normcase(os.path.abspath(path))] = dst
            except OSError as exc:
                log.info("could not back up %s: %s", path, exc)
    return copies


def _replace(src: str, dst: str, tries: int = 10):
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:          # RetroArch may still hold the file for a moment
            if i == tries - 1:
                raise
            time.sleep(0.2)


def _wait_stable(path: str, wait_s: float = 3.0):
    last, deadline = None, time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            st = os.stat(path)
            cur = (st.st_mtime_ns, st.st_size)
        except OSError:
            cur = None
        if cur is not None and cur == last:
            return
        last = cur
        time.sleep(0.25)


def ra_save_slot(ra, current: int, target: int, saves_dir: str, rom_base: str,
                 wait_s: float = 8.0, backup_root: str = None) -> tuple:
    """Saves into slot `target` using RetroArch's own commands: step its slot from `current`
    (STATE_SLOT_PLUS/MINUS) and SAVE_STATE. RetroArch can't report its slot, so as a safety net
    the menu checks which file was written; if it landed elsewhere (slot changed by a hotkey,
    say) the save is moved into place and anything it overwrote is restored.
    Returns (kind, message, slot RetroArch is really on afterwards)."""
    import shutil
    import tempfile
    if ra.query("GET_STATUS") is None:
        return ("error", RA_OFF, current)
    dirs = state_dirs(ra, saves_dir)
    backup_dir = tempfile.mkdtemp(prefix="pausemenu-", dir=backup_root)
    try:
        backups = _backup_game_states(dirs, rom_base, backup_dir)
        before = snapshot_states(dirs)
        cmd, n = slot_steps(current, target)
        for _ in range(n):
            ra.send(cmd)
            time.sleep(0.05)
        ra.send("SAVE_STATE")
        written, deadline = None, time.monotonic() + wait_s
        while written is None and time.monotonic() < deadline:
            time.sleep(0.25)
            after = snapshot_states(dirs)
            changed = [p for p, sig in after.items() if before.get(p) != sig]
            if changed:
                own = [p for p in changed if parse_state_name(p)[0] == rom_base]
                written = (own or changed)[0]
        if written is None:
            return ("error", "Save did not complete - RetroArch wrote no save file. "
                             "This core may not support save states.", target)
        _wait_stable(written)
        thumb = written + ".png"
        t_end = time.monotonic() + 1.5           # the screenshot is written just after the state
        while time.monotonic() < t_end and not (os.path.isfile(thumb)
                                                and os.path.getmtime(thumb) >= os.path.getmtime(written) - 2):
            time.sleep(0.2)
        _wait_stable(thumb, 1.5)
        base, slot_written = parse_state_name(written)
        if slot_written != target:
            dest = os.path.join(os.path.dirname(written), base + state_suffix(target))
            _replace(written, dest)
            if os.path.isfile(thumb):
                _replace(thumb, dest + ".png")
            elif os.path.isfile(dest + ".png"):
                os.remove(dest + ".png")           # old screenshot would show the wrong picture
            for orig in (written, thumb):          # put back what RetroArch overwrote in its own slot
                copy = backups.get(os.path.normcase(os.path.abspath(orig)))
                if copy:
                    shutil.copy2(copy, orig)
            log.info("RetroArch saved to slot %s, not %s - moved it into place (%s)", slot_written, target, dest)
        return ("ok", f"Saved to slot {target}.", slot_written)
    finally:
        shutil.rmtree(backup_dir, ignore_errors=True)


def ra_load_slot(ra: RetroArch, slot: int) -> tuple:
    if ra.query("GET_STATUS") is None:
        return ("error", RA_OFF)
    if ra.query(f"LOAD_STATE_SLOT {slot}", timeout=2.0) is None:
        return ("error", "RetroArch did not answer the load request.")
    return ("ok", f"Loaded slot {slot}.")


# Aspect ratio -------------------------------------------------------------
# (key, label, RetroArch aspect_ratio_index or None = remove our override).
# Index numbers are RetroArch's own list, which RetroBat's choices follow one-to-one.
# ---------------- standalone save states ----------------
# PCSX2: its own remote-control protocol (PINE, TCP 28011): "save to slot N" / "load slot N".
# Dolphin: the keyboard hotkeys RetroBat writes into Dolphin's Hotkeys.ini on every launch
# (F2 save / F4 load the selected slot, F7 / F6 next / previous slot; 10 slots that wrap).
STATE_SLOTS = range(1, 11)
THUMB_DIR = BASE_DIR / "thumbs"


def _wait_new_file(snapshot, rx, wait_s: float, poll: float = 0.25):
    """Wait until a file matching rx (in snapshot's folder) is new or changed and stops growing."""
    folder, before = snapshot
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            names = os.listdir(folder)
        except OSError:
            names = []
        for n in names:
            m = rx.match(n)
            if not m:
                continue
            p = os.path.join(folder, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if before.get(n) != (st.st_mtime, st.st_size):
                _wait_stable(p, 3.0)
                return p, m
        time.sleep(poll)
    return None, None


def _snapshot(folder: str):
    out = {}
    try:
        for n in os.listdir(folder):
            try:
                st = os.stat(os.path.join(folder, n))
                out[n] = (st.st_mtime, st.st_size)
            except OSError:
                pass
    except OSError:
        pass
    return folder, out


def free_or_oldest_slot(cards: list) -> int:
    used = {c["slot"] for c in cards}
    free = [s for s in STATE_SLOTS if s not in used]
    if free:
        return free[0]
    return min(cards, key=lambda c: c["mtime"])["slot"]


class Pine:
    """Minimal PCSX2 PINE client. Message: u32 size (incl. itself) + u8 opcode + args.
    Reply: u32 size + u8 result (0 = ok) + data."""
    SAVE, LOAD, TITLE, ID, UUID, STATUS = 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x0F

    def __init__(self, port: int = 28011, host: str = "127.0.0.1", timeout: float = 2.0):
        self.addr, self.timeout = (host, port), timeout

    def call(self, opcode: int, payload: bytes = b""):
        import struct
        msg = struct.pack("<IB", 5 + len(payload), opcode) + payload
        with socket.create_connection(self.addr, timeout=self.timeout) as s:
            s.sendall(msg)
            head = self._recv(s, 4)
            size = struct.unpack("<I", head)[0]
            body = self._recv(s, size - 4)
        return body[0], body[1:]

    @staticmethod
    def _recv(s, n):
        buf = b""
        while len(buf) < n:
            chunk = s.recv(n - len(buf))
            if not chunk:
                raise OSError("PINE connection closed")
            buf += chunk
        return buf

    def text(self, opcode: int):
        import struct
        code, data = self.call(opcode)
        if code != 0 or len(data) < 4:
            return None
        n = struct.unpack("<I", data[:4])[0]
        return data[4:4 + n].split(b"\0", 1)[0].decode("utf-8", "replace")


def ini_get(path: str, section: str, key: str):
    sec = None
    try:
        lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        return None
    for ln in lines:
        t = ln.strip()
        if t.startswith("[") and t.endswith("]"):
            sec = t[1:-1]
        elif sec == section and "=" in t and t.split("=", 1)[0].strip() == key:
            return t.split("=", 1)[1].strip()
    return None


def ini_set(path: str, section: str, key: str, value: str) -> bool:
    """Set key=value in [section], keeping every other line as it is. Returns True if changed."""
    raw = open(path, encoding="utf-8", errors="replace", newline="").read()
    nl = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.split(nl)
    sec, out, done, changed = None, [], False, False
    for i, ln in enumerate(lines):
        t = ln.strip()
        if t.startswith("[") and t.endswith("]"):
            if sec == section and not done:
                out.append(f"{key} = {value}"); done = changed = True
            sec = t[1:-1]
        elif sec == section and not done and "=" in t and t.split("=", 1)[0].strip() == key:
            done = True
            if t.split("=", 1)[1].strip() != value:
                out.append(f"{key} = {value}"); changed = True
                continue
        out.append(ln)
    if not done:
        if sec != section:
            out += [f"[{section}]"]
        out.append(f"{key} = {value}"); changed = True
    if changed:
        bak = path + ".bak-pausemenu"
        if not os.path.exists(bak):
            open(bak, "w", encoding="utf-8", newline="").write(raw)
        tmp = path + ".tmp-pausemenu"
        open(tmp, "w", encoding="utf-8", newline="").write(nl.join(out))
        os.replace(tmp, path)
    return changed


def ensure_pcsx2_pine(emu_dir: str) -> bool:
    """Switch on PCSX2's remote control (RetroBat never sets or resets it). True if it was off."""
    ini = os.path.join(emu_dir, "inis", "PCSX2.ini")
    if not os.path.isfile(ini):
        return False
    changed = ini_set(ini, "EmuCore", "EnablePINE", "true")
    if (ini_get(ini, "EmuCore", "PINESlot") or "") == "":
        ini_set(ini, "EmuCore", "PINESlot", "28011")
    return changed


class Pcsx2States:
    name = "PCSX2"

    def __init__(self, emu_dir: str, pine=None):
        self.emu_dir = emu_dir
        self.pine = pine or Pine(int(ini_get(os.path.join(emu_dir, "inis", "PCSX2.ini"), "EmuCore", "PINESlot") or 28011))
        folder = ini_get(os.path.join(emu_dir, "inis", "PCSX2.ini"), "Folders", "Savestates") or "sstates"
        self.dir = folder if os.path.isabs(folder) else os.path.join(emu_dir, folder)
        self.serial = None

    def _rx(self):
        return re.compile(r"^%s \(([0-9A-Fa-f]{8})\)\.(\d\d)\.p2s$" % re.escape(self.serial), re.I)

    def ready(self):
        """None if PCSX2 answers, else a message for the player."""
        try:
            self.serial = self.serial or self.pine.text(Pine.ID)
        except OSError:
            turned_on = ensure_pcsx2_pine(self.emu_dir)
            log.info("PCSX2 PINE not answering (switched on in PCSX2.ini: %s)", turned_on)
            return ("PCSX2's remote control was off. It's switched on now - close the game and start it "
                    "again once, then saving works.")
        if not self.serial:
            return "PCSX2 isn't running a game right now."
        return None

    def list(self) -> list:
        if not self.serial:
            return []
        rx, out = self._rx(), []
        try:
            names = os.listdir(self.dir)
        except OSError:
            names = []
        for n in names:
            m = rx.match(n)
            if not m:
                continue
            p = os.path.join(self.dir, n)
            out.append({"slot": int(m.group(2)), "path": p, "mtime": os.path.getmtime(p), "thumb": self.thumb(p)})
        out.sort(key=lambda c: c["mtime"], reverse=True)
        return out

    @staticmethod
    def thumb(p2s: str):
        """PCSX2 keeps a screenshot inside each .p2s (a zip): Screenshot.png."""
        import zipfile
        dst = THUMB_DIR / "pcsx2" / (os.path.basename(p2s) + ".png")
        try:
            if dst.exists() and dst.stat().st_mtime >= os.path.getmtime(p2s):
                return str(dst)
            with zipfile.ZipFile(p2s) as z:
                name = next((n for n in z.namelist() if n.lower().endswith("screenshot.png")), None)
                if not name:
                    return None
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(z.read(name))
            return str(dst)
        except Exception:
            return None

    def save(self, slot: int, shot=None, wait_s: float = 25.0):
        snap = _snapshot(self.dir)
        code, _ = self.pine.call(Pine.SAVE, bytes([slot]))
        if code != 0:
            return "error", "PCSX2 refused to save."
        rx = re.compile(r"^%s \(([0-9A-Fa-f]{8})\)\.(%02d)\.p2s$" % (re.escape(self.serial), slot), re.I)
        path, _ = _wait_new_file(snap, rx, wait_s)
        if not path:
            return "error", "PCSX2 didn't write the save file."
        return "ok", f"Saved to slot {slot}."

    def load(self, slot: int):
        if not any(c["slot"] == slot for c in self.list()):
            return "error", f"Slot {slot} is empty."
        code, _ = self.pine.call(Pine.LOAD, bytes([slot]))
        if code != 0:
            return "error", "PCSX2 refused to load."
        time.sleep(0.8)
        return "ok", f"Loaded slot {slot}."


# Dolphin: VK and scan codes of the keys RetroBat binds (Dolphin.Controllers.cs WriteKBHotkeys).
DOLPHIN_KEYS = {"save": (0x71, 0x3C), "load": (0x73, 0x3E), "next": (0x76, 0x41), "prev": (0x75, 0x40)}


def disc_game_id(rom: str):
    """6-character GameCube/Wii game ID from the disc image header (iso/gcm, rvz/wia, wbfs, ciso)."""
    try:
        if rom.lower().endswith(".m3u"):
            first = next((ln.strip() for ln in open(rom, encoding="utf-8", errors="replace")
                          if ln.strip() and not ln.startswith("#")), None)
            if not first:
                return None
            rom = os.path.join(os.path.dirname(rom), first)
        with open(rom, "rb") as f:
            head = f.read(0x8000 + 8)
    except OSError:
        return None
    ext = os.path.splitext(rom)[1].lower()
    if head[:4] in (b"RVZ\x01", b"WIA\x01"):
        off = 0x58                      # wia_file_head_t (0x48) + 4 x u32, then the disc header copy
    elif head[:4] == b"WBFS":
        off = 0x200
    elif head[:4] == b"CISO":
        off = 0x8000
    elif ext in (".iso", ".gcm"):
        off = 0
    else:
        return None
    gid = head[off:off + 6]
    if len(gid) == 6 and all(48 <= b <= 57 or 65 <= b <= 90 for b in gid):
        return gid.decode()
    return None


class DolphinStates:
    name = "Dolphin"

    def __init__(self, emu_dir: str, rom: str, press, focus=lambda: None):
        self.user = os.path.join(emu_dir, "User")
        self.dir = os.path.join(self.user, "StateSaves")
        self.qt_ini = os.path.join(self.user, "Config", "QT.ini")
        self.press, self.focus = press, focus
        self.game_id = disc_game_id(rom)
        self.slot = self.read_slot() or 1

    def read_slot(self):
        try:
            v = int(ini_get(self.qt_ini, "Emulation", "StateSlot") or 0)
        except ValueError:
            return None
        return v if v in STATE_SLOTS else None

    def ready(self):
        return None

    def _rx(self, slot=None):
        gid = re.escape(self.game_id) if self.game_id else r"[0-9A-Z]{6}"
        num = "%02d" % slot if slot else r"\d\d"
        return re.compile(r"^(%s)\.s(%s)$" % (gid, num))

    def list(self) -> list:
        if not self.game_id:
            return []
        out, rx = [], self._rx()
        try:
            names = os.listdir(self.dir)
        except OSError:
            names = []
        for n in names:
            m = rx.match(n)
            if m and int(m.group(2)) in STATE_SLOTS:
                p = os.path.join(self.dir, n)
                t = THUMB_DIR / "dolphin" / (n + ".png")
                out.append({"slot": int(m.group(2)), "path": p, "mtime": os.path.getmtime(p),
                            "thumb": str(t) if t.exists() else None})
        out.sort(key=lambda c: c["mtime"], reverse=True)
        return out

    def _go_to(self, slot: int):
        cur = self.read_slot() or self.slot          # Dolphin stores the selected slot in QT.ini
        fwd, back = (slot - cur) % 10, (cur - slot) % 10
        keys = ["next"] * fwd if fwd <= back else ["prev"] * back
        self.focus()
        for k in keys:
            self.press(*DOLPHIN_KEYS[k])
            time.sleep(0.12)
        self.slot = slot
        if keys:                                      # give Dolphin a moment to write QT.ini
            deadline = time.monotonic() + 1.2
            while time.monotonic() < deadline and self.read_slot() not in (slot,):
                time.sleep(0.1)
        return keys

    def save(self, slot: int, shot=None, wait_s: float = 15.0):
        snap = _snapshot(self.dir)
        self._go_to(slot)
        self.press(*DOLPHIN_KEYS["save"])
        path, m = _wait_new_file(snap, self._rx(), wait_s)
        if not path:
            return "error", "Dolphin didn't write a save file."
        self.game_id, real = m.group(1), int(m.group(2))
        self.slot = real
        if shot is not None:
            try:
                t = THUMB_DIR / "dolphin" / (os.path.basename(path) + ".png")
                t.parent.mkdir(parents=True, exist_ok=True)
                im = shot.copy()
                im.thumbnail((640, 360))
                im.save(t)
            except Exception as exc:
                log.info("Dolphin thumbnail not saved: %s", exc)
        if real != slot:
            return "ok", f"Saved to slot {real} (Dolphin was on another slot)."
        return "ok", f"Saved to slot {slot}."

    def load(self, slot: int):
        if not any(c["slot"] == slot for c in self.list()):
            return "error", f"Slot {slot} is empty."
        self._go_to(slot)
        if self.read_slot() not in (None, slot):
            return "error", "Dolphin didn't switch slot - nothing loaded."
        self.press(*DOLPHIN_KEYS["load"])
        time.sleep(1.0)
        return "ok", f"Loaded slot {slot}."


def press_key(vk: int, scan: int, hold: float = 0.1):
    """Key tap as hardware input (scan code), which Dolphin's DirectInput keyboard sees."""
    user32.keybd_event(vk, scan, 0x0008, 0)            # KEYEVENTF_SCANCODE
    time.sleep(hold)
    user32.keybd_event(vk, scan, 0x0008 | 0x0002, 0)   # + KEYEVENTF_KEYUP


ASPECT_CHOICES = [("default", "Default (RetroBat)", None), ("core", "Core provided", 22),
                  ("4/3", "4:3", 0), ("16/9", "16:9", 1), ("full", "Full screen (stretch)", 24),
                  ("squarepixel", "Square pixel", 21)]
ASPECT_KEYS = ("aspect_ratio_index", "video_aspect_ratio_auto")


def aspect_key_for_index(index):
    for key, _, idx in ASPECT_CHOICES:
        if idx is not None and idx == index:
            return key
    return "default" if index is None else f"index {index}"


def core_display_name(retrobat_root: str, core: str):
    """RetroArch's name for a core (its config folder name), from the core's .info file."""
    if not retrobat_root or not core:
        return None
    info = os.path.join(retrobat_root, "emulators", "retroarch", "info", f"{core}_libretro.info")
    return read_cfg_value(info, "corename")


def override_path(retrobat_root: str, corename: str, rom_base: str) -> str:
    return os.path.join(retrobat_root, "emulators", "retroarch", "config", corename, rom_base + ".cfg")


def read_override_aspect(path: str):
    if read_cfg_value(path, "video_aspect_ratio_auto") == "true":
        return None
    value = read_cfg_value(path, "aspect_ratio_index")
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _other_lines(path: str) -> list:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    rx = re.compile(r"^\s*(" + "|".join(ASPECT_KEYS) + r")\s*=")
    return [ln for ln in lines if ln.strip() and not rx.match(ln)]


def write_override_aspect(path: str, index: int):
    lines = _other_lines(path) + [f'aspect_ratio_index = "{index}"', 'video_aspect_ratio_auto = "false"']
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


def clear_override_aspect(path: str):
    """Removes only our aspect keys; deletes the file if nothing else is left in it."""
    if not os.path.exists(path):
        return
    rest = _other_lines(path)
    if rest:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(rest) + "\n")
    else:
        os.remove(path)


def es_launch(rom: str, port: int = 1234, attempts: int = 6, delay: float = 1.0) -> bool:
    """Asks RetroBat (EmulationStation's local web API) to start a game."""
    import urllib.request
    for _ in range(attempts):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/launch", data=rom.encode("utf-8"), method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:
                if 200 <= resp.status < 300:
                    return True
        except Exception as exc:
            log.info("RetroBat launch request failed (%s)", exc)
        time.sleep(delay)
    return False


# RetroBat runs RetroArch with auto_overrides_enable = false, so per-game override files are ignored.
# The menu uses RetroBat's own per-game "GAME ASPECT RATIO" setting (system["rom"].ratio) instead.
RA_ASPECT_CHOICES = [("core", "Core provided"), ("4/3", "4:3"), ("16/9", "16:9"), ("8/7", "8:7"),
                     ("squarepixel", "Square pixel"), ("full", "Full screen (stretch)")]


def apply_aspect_retroarch(ra: RetroArch, ra_slot: int, saves_dir: str, rom_base: str, apply_setting,
                           label: str, quit_game, launch_game, wait_s: float = 45.0) -> tuple:
    """Save place -> write RetroBat setting -> close game -> relaunch through RetroBat -> load place.
    Returns (kind, message, slot RetroArch is on)."""
    target = next_free_slot(list_saves(saves_dir, rom_base))
    kind, msg, _ = ra_save_slot(ra, ra_slot, target, saves_dir, rom_base)
    slot = target
    if kind != "ok":
        return ("error", "Aspect not changed: could not save your place first. " + msg, ra_slot)
    apply_setting()
    quit_game()
    if not launch_game():
        return ("partial", f"Aspect set to {label}. Start the game again - your place is in slot {slot}.", slot)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        status = ra.query("GET_STATUS", timeout=1.0) or ""
        if "PLAYING" in status or "PAUSED" in status:
            break
        time.sleep(0.5)
    else:
        return ("partial", f"Aspect set to {label}. Load slot {slot} to continue.", slot)
    time.sleep(1.5)                  # let the core finish booting before restoring
    loaded = ra.query(f"LOAD_STATE_SLOT {slot}", timeout=2.0) is not None
    ra.send(f"SHOW_MSG Aspect ratio: {label}" + (f" - restored slot {slot}" if loaded else ""))
    if not loaded:
        return ("partial", f"Aspect set to {label}. Load slot {slot} to continue.", slot)
    return ("ok", f"Aspect set to {label}; restored slot {slot}.", slot)


# Standalone emulators ------------------------------------------------------
# RetroBat's emulatorLauncher reads es_settings.cfg every time a game starts and
# applies per-game keys written as  system["romfile.ext"].feature  (Program.cs).
# The menu writes that key, then closes the game and asks RetroBat to start it again.
ES_DIR = ("emulationstation", ".emulationstation")


def es_file(root: str, name: str) -> str:
    return os.path.join(root, *ES_DIR, name) if root else ""


def _pretty_choice(name: str) -> str:
    s = re.sub(r"(\d+)\s*/\s*(\d+)", r"\1:\2", (name or "").strip())
    return s[:1].upper() + s[1:].lower() if s else s


_ASPECT_SWITCHES = ("hypseus_stretch", "stretchtodisplay")


def aspect_feature(features_path: str, emulator: str):
    """The RetroBat aspect-ratio option for a standalone emulator, from es_features.cfg.
    Returns {"key", "title", "choices": [(value, label)]} or None if it has none."""
    try:
        root = ET.parse(features_path).getroot()
    except (OSError, ET.ParseError):
        return None
    shared = {f.get("value"): f for sf in root.iter("sharedFeatures") for f in sf.iter("feature")}
    e = (emulator or "").lower()
    for emu in root.iter("emulator"):
        names = [n.strip().lower() for n in (emu.get("name") or "").split(",")]
        if e not in names:
            continue
        feats = []
        for node in emu.iter():
            if node.tag == "feature":
                feats.append(node)
            elif node.tag == "sharedFeature" and node.get("value") in shared:
                feats.append(shared[node.get("value")])

        def has_choices(f):
            return any(True for _ in f.iter("choice"))

        def title(f):
            return (f.get("name") or "").upper()

        pick = (next((f for f in feats if title(f) == "GAME ASPECT RATIO" and has_choices(f)), None)
                or next((f for f in feats if "ASPECT RATIO" in title(f) and has_choices(f)
                         and not any(w in title(f) for w in ("WII", "FMV", "IGNORE"))), None)
                or next((f for f in feats if f.get("value") == "widescreen" and has_choices(f)), None)
                or next((f for f in feats if f.get("value") in _ASPECT_SWITCHES), None))
        if pick is None:
            return None
        choices, seen = [], set()
        for c in pick.iter("choice"):
            v = c.get("value")
            if v is None or v in seen:
                continue
            seen.add(v)
            label = _pretty_choice(c.get("name") or v)
            if v.lower().startswith("auto"):
                label = "Auto (game decides)"
            elif label in ("On", "Off"):
                label = f"{_pretty_choice(pick.get('name') or '')} {label.lower()}".strip()
            choices.append((v, label))
        if not choices:
            choices = [("1", _pretty_choice(pick.get("name") or "On"))]
        return {"key": pick.get("value"), "title": pick.get("name") or "", "choices": choices}
    return None


# ---------------- filters (RetroBat "shader sets") ----------------
# RetroBat's own sets live in system/shaders/configs/<set>/rendering-defaults.yml. Order and names shown here:
FILTER_SETS = [("retro", "Sharp & clean"), ("zfast", "CRT (light)"), ("curvature", "CRT (curved)"),
               ("crt-new-pixie", "CRT (Pixie)"), ("crt-royale", "CRT (Royale, heavy)"), ("scanlines", "Scanlines"),
               ("ntsc", "NTSC TV signal"), ("tvout", "TV out"), ("vhs", "VHS tape"), ("flatten-glow", "Soft glow"),
               ("enhanced", "HQ2x smoothing"), ("scalefx", "ScaleFX smoothing"), ("xbrz-5x", "xBRZ smoothing"),
               ("handheld", "Handheld screen")]
FILTER_OFF = ("none", "Off (sharp pixels)")
FILTER_SMOOTH = ("smooth", "Smooth (bilinear)")


def read_shader_yml(path: str) -> dict:
    """Minimal reader for RetroBat's rendering-defaults.yml: {section: {key: value}}."""
    out, cur = {}, None
    try:
        lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        return out
    for ln in lines:
        body = ln.split("#", 1)[0].rstrip()
        if not body.strip():
            continue
        if not body[0].isspace() and body.endswith(":"):
            cur = out.setdefault(body[:-1].strip(), {})
        elif cur is not None and ":" in body:
            k, v = body.strip().split(":", 1)
            cur[k.strip()] = v.strip().strip('"').strip("'")
    return out


def ra_shader_kind(video_driver: str):
    """(folder, extension, yml key) for RetroArch's video driver."""
    d = (video_driver or "").strip().strip('"').lower()
    if d == "gl":
        return "shaders_glsl", ".glslp", "shaderGL"
    if d == "d3d12":
        return "shaders_slang", ".slangp", "shaderdx12"
    return "shaders_slang", ".slangp", "shader"           # d3d11, vulkan, glcore, d3d10


def ra_filter_choices(root: str, system: str, video_driver: str) -> list:
    """[(key, label, absolute preset path)] the running RetroArch can load right now."""
    folder, ext, ykey = ra_shader_kind(video_driver)
    sdir = os.path.join(root, "emulators", "retroarch", "shaders", folder)
    out = []
    off = os.path.join(sdir, "nearest" + ext)                # "off" = plain nearest-neighbour pass
    if os.path.isfile(off):
        out.append((FILTER_OFF[0], FILTER_OFF[1], off))
    smooth = os.path.join(sdir, "bilinear" + ext)
    if os.path.isfile(smooth):
        out.append((FILTER_SMOOTH[0], FILTER_SMOOTH[1], smooth))
    cdir = os.path.join(root, "system", "shaders", "configs")
    for name, label in FILTER_SETS:
        y = read_shader_yml(os.path.join(cdir, name, "rendering-defaults.yml"))
        sec = y.get(system) or {}
        rel = sec.get(ykey) or sec.get("shader") or (y.get("default") or {}).get(ykey) \
            or (y.get("default") or {}).get("shader")
        if not rel or rel.lower() in ("none", "disabled"):
            continue
        full = os.path.join(sdir, *rel.replace("\\", "/").split("/"))
        if not full.lower().endswith(ext):
            full += ext
        if os.path.isfile(full):
            out.append((name, label, full))
    return out


def ra_shader_result(log_path: str, start: int, wait_s: float = 6.0):
    """Read RetroArch's log (RetroBat starts it with --log-file) from byte `start` and report whether the
    filter was applied: 'ok', 'failed' or None (nothing logged in time)."""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            with open(log_path, "rb") as f:
                f.seek(start)
                text = f.read().decode("utf-8", "replace")
        except OSError:
            text = ""
        if "[Shaders] Applying shader" in text or "Applying shader:" in text:
            return "ok"
        if "Failed to apply shader" in text or "Command \"" in text and "failed" in text:
            return "failed"
        time.sleep(0.3)
    return None


def emulator_has_feature(features_path: str, emulator: str, value: str) -> bool:
    """True if es_features.cfg gives this standalone emulator the RetroBat option `value`."""
    try:
        root = ET.parse(features_path).getroot()
    except (OSError, ET.ParseError):
        return False
    e = (emulator or "").lower()
    for emu in root.iter("emulator"):
        if e not in [n.strip().lower() for n in (emu.get("name") or "").split(",")]:
            continue
        for node in emu.iter():
            if node.tag in ("feature", "sharedFeature") and node.get("value") == value:
                return True
    return False


def standalone_shader(yml: dict, system: str, emulator: str, core: str = ""):
    """What RetroBat's SystemShaders.GetShader picks for a standalone emulator: the system's section,
    then "default"; key "<emulator>.<core>" or "<emulator>"; None if the set has nothing for it."""
    for sec in (system, "default"):
        d = yml.get(sec) or {}
        for k in ([f"{emulator}.{core}"] if core else []) + [emulator]:
            if k in d:
                v = d[k]
                return None if "disabled" in v.lower() else v
    return None


def standalone_filter_choices(root: str, system: str = "", emulator: str = "", core: str = "") -> list:
    """RetroBat shader sets that really change this standalone emulator. RetroBat applies them through
    ReShade, which only loads an effect written as Name@file.fx (ReshadeManager.Setup); Ares reads its own
    "ares" entry. Sets without an entry for the emulator would silently do nothing, so they are left out."""
    cdir = os.path.join(root, "system", "shaders", "configs")
    e = (emulator or "").lower()
    out = []
    for name, label in FILTER_SETS:
        y = read_shader_yml(os.path.join(cdir, name, "rendering-defaults.yml"))
        v = standalone_shader(y, system, e, core)
        if v and ("@" in v or e == "ares"):
            out.append((name, label, name))
    return ([(FILTER_OFF[0], "Off", "none")] + out) if out else []


def current_filter(settings_path: str, system: str, rom: str) -> str:
    """The filter RetroBat will use for this game: per-game, then system, then global setting."""
    for scope in (lambda f: es_game_key(system, rom, f), lambda f: f"{system}.{f}", lambda f: f"global.{f}"):
        shader = read_es_setting(settings_path, scope("shaderset"))
        smooth = read_es_setting(settings_path, scope("smooth"))
        if shader not in (None, "", "none"):
            return shader
        if smooth in ("1", "true"):
            return FILTER_SMOOTH[0]
        if shader == "none" or smooth in ("0", "false"):
            return FILTER_OFF[0]
    return ""


def filter_settings(system: str, rom: str, key: str) -> dict:
    """RetroBat per-game settings that make `key` stick for next time (None = remove)."""
    sh, sm = es_game_key(system, rom, "shaderset"), es_game_key(system, rom, "smooth")
    if key == "default":
        return {sh: None, sm: None}
    if key == FILTER_SMOOTH[0]:
        return {sh: "none", sm: "1"}
    if key == FILTER_OFF[0]:
        return {sh: "none", sm: "0"}
    return {sh: key, sm: "0"}


def es_game_key(system: str, rom: str, feature: str) -> str:
    fn = PureWindowsPath(rom).name.replace("=", "").replace("#", "")
    return f'{system}["{fn}"].{feature}'


_ES_NAME_RX = re.compile(r'\bname="([^"]*)"')
_ES_VALUE_RX = re.compile(r'\bvalue="([^"]*)"')


def _es_line_name(line: str):
    m = _ES_NAME_RX.search(line)
    return html.unescape(m.group(1)) if m else None


def _xml_attr(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def read_es_setting(path: str, name: str):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if _es_line_name(line) == name:
                    m = _ES_VALUE_RX.search(line)
                    return html.unescape(m.group(1)) if m else ""
    except OSError:
        pass
    return None


def write_es_setting(path: str, name: str, value):
    """Sets (or with value None removes) one <string> key, leaving every other line untouched."""
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = [ln for ln in text.splitlines(keepends=True) if _es_line_name(ln) != name]
    if value is not None:
        end = max((i for i, ln in enumerate(lines) if "</config>" in ln), default=None)
        if end is None:
            raise ValueError("es_settings.cfg has no </config> line")
        lines.insert(end, f'\t<string name="{_xml_attr(name)}" value="{_xml_attr(str(value))}" />{nl}')
    backup = path + ".bak-pausemenu"
    if not os.path.exists(backup):
        with open(backup, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
    tmp = path + ".pausemenu-tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write("".join(lines))
    os.replace(tmp, path)


def load_store(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_store(path: str, data: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def resync_es_settings(settings_path: str, store: dict) -> tuple:
    """RetroBat rewrites es_settings.cfg from memory and drops keys it did not load.
    Put ours back; if the user has since changed one in RetroBat, theirs wins.
    Returns (store, number restored)."""
    restored, keep = 0, {}
    for name, value in store.items():
        cur = read_es_setting(settings_path, name)
        if cur is None:
            write_es_setting(settings_path, name, value)
            restored += 1
            keep[name] = value
        elif cur == value:
            keep[name] = value
    return keep, restored


def restore_settings(store_path: str, settings_path: str) -> int:
    """Put back the menu's per-game choices RetroBat dropped (it rewrites es_settings.cfg from memory).
    Run by RetroBat's game-start script (pausemenu-settings-wait.bat), which RetroBat waits for, right
    before emulatorLauncher reads es_settings.cfg. Only missing keys are written; a value the user has
    since changed in RetroBat is left alone. Returns how many were put back."""
    n = 0
    for name, value in load_store(store_path).items():
        if read_es_setting(settings_path, name) is None:
            write_es_setting(settings_path, name, value)
            n += 1
    return n


def relaunch_game(quit_game, launch_game, ok_msg: str, fail_msg: str) -> tuple:
    quit_game()
    if not launch_game():
        return ("partial", fail_msg, 0)
    return ("ok", ok_msg, 0)


# --------------------------------------------------------------------------
# Windows layer
# --------------------------------------------------------------------------
if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HANDLE
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]

    class XINPUT_GAMEPAD(ctypes.Structure):
        _fields_ = [("wButtons", wintypes.WORD), ("bLeftTrigger", ctypes.c_ubyte),
                    ("bRightTrigger", ctypes.c_ubyte), ("sThumbLX", ctypes.c_short),
                    ("sThumbLY", ctypes.c_short), ("sThumbRX", ctypes.c_short),
                    ("sThumbRY", ctypes.c_short)]

    class XINPUT_STATE(ctypes.Structure):
        _fields_ = [("dwPacketNumber", wintypes.DWORD), ("Gamepad", XINPUT_GAMEPAD)]

    class XINPUT_BATTERY_INFORMATION(ctypes.Structure):
        _fields_ = [("BatteryType", ctypes.c_ubyte), ("BatteryLevel", ctypes.c_ubyte)]

    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]

HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x10, 0x40


def mutex_name():
    import hashlib
    install = os.path.normcase(str(BASE_DIR.resolve())).encode("utf-8")
    return "Local\\RetroPauseMenu-" + hashlib.sha256(install).hexdigest()[:20]


def ensure_listener():
    """Recover the listener at game launch if it was closed after ES started."""
    import subprocess
    kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenMutexW(0x00100000, False, mutex_name())
    if handle:
        kernel32.CloseHandle(handle)
        return
    if ctypes.get_last_error() != 2:
        return
    if getattr(sys, "frozen", False):
        command = [sys.executable]
    else:
        command = [str(Path(sys.executable).with_name("pythonw.exe")), str(BASE_DIR / "pausemenu.py")]
    # The built .exe unpacks to a temp folder it deletes on exit. Without this the new copy would
    # share this short-lived process's folder and break as soon as it is removed.
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    subprocess.Popen(command, cwd=BASE_DIR, env=env, creationflags=subprocess.CREATE_NO_WINDOW)


def acquire_single_instance():
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateMutexW(None, False, mutex_name())
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def set_dpi_aware():
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def vk_for(key: str):
    key = (key or "").strip().upper()
    m = re.fullmatch(r"F([1-9]|1[0-9]|2[0-4])", key)
    return 0x6F + int(m.group(1)) if m else None


def force_foreground(hwnd):
    """Windows only lets the foreground app hand over focus; a tap of Alt gets us there."""
    try:
        user32.keybd_event(0x12, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(0x12, 0, 2, 0)
    except Exception as exc:
        log.info("foreground failed: %s", exc)


def monitor_rect(hwnd):
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    hmon = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        r = mi.rcMonitor
        return r.left, r.top, r.right - r.left, r.bottom - r.top
    return 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def windows_of(pids: set) -> list:
    found = []

    def cb(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    return found


def is_topmost(hwnd) -> bool:
    return bool(user32.GetWindowLongW(hwnd, -20) & 0x8)  # GWL_EXSTYLE, WS_EX_TOPMOST


def set_topmost(hwnd, on: bool, activate: bool = False):
    flags = SWP_NOSIZE | SWP_NOMOVE | (0 if activate else SWP_NOACTIVATE)
    user32.SetWindowPos(hwnd, HWND_TOPMOST if on else HWND_NOTOPMOST, 0, 0, 0, 0, flags)


class XInput:
    def __init__(self):
        self.dll = None
        for name in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
            try:
                self.dll = ctypes.WinDLL(name)
                log.info("Using %s", name)
                break
            except OSError:
                continue
        self.has_battery = self.dll is not None and hasattr(self.dll, "XInputGetBatteryInformation")

    def state(self, i):
        if not self.dll:
            return None
        st = XINPUT_STATE()
        return st if self.dll.XInputGetState(i, ctypes.byref(st)) == 0 else None

    def battery(self, i):
        if not self.has_battery:
            return None
        bi = XINPUT_BATTERY_INFORMATION()
        if self.dll.XInputGetBatteryInformation(i, 0, ctypes.byref(bi)) == 0:
            return bi.BatteryType, bi.BatteryLevel
        return None


class Volume:
    """Windows master volume (default playback device)."""

    def _endpoint(self):
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        dev = AudioUtilities.GetSpeakers()
        ep = getattr(dev, "EndpointVolume", None)   # newer pycaw
        if ep is not None:
            return ep
        from comtypes import CLSCTX_ALL
        iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        return ctypes.cast(iface, ctypes.POINTER(IAudioEndpointVolume))

    def get(self):
        try:
            return int(round(self._endpoint().GetMasterVolumeLevelScalar() * 100))
        except Exception as exc:
            log.info("volume read failed: %s", exc)
            return None

    def set(self, pct: int):
        try:
            self._endpoint().SetMasterVolumeLevelScalar(max(0, min(100, pct)) / 100.0, None)
        except Exception as exc:
            log.info("volume set failed: %s", exc)


class GameSession:
    """The running game: RetroBat's emulatorLauncher.exe and the emulator it started."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.launcher = None
        self.args: dict = {}
        self.root = ""
        self.suspended: list = []

    def find_launcher(self):
        import psutil
        install = Path(self.cfg.get("retrobat_root") or BASE_DIR.parent)
        expected = (install / "emulationstation/emulatorLauncher.exe").resolve()
        for p in psutil.process_iter(["name"]):
            if (p.info.get("name") or "").lower() == "emulatorlauncher.exe":
                try:
                    if Path(p.exe()).resolve() != expected:
                        continue
                    cmd = p.cmdline()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
                if any(a.lower() == "-rom" for a in cmd):
                    return p, cmd
        return None, None

    def refresh(self) -> bool:
        proc, cmd = self.find_launcher()
        self.launcher = proc
        if not proc:
            return False
        self.args = parse_launcher_args(cmd)
        if self.cfg.get("retrobat_root"):
            self.root = self.cfg["retrobat_root"]
        else:
            try:
                self.root = str(Path(proc.exe()).parent.parent)
            except Exception:
                self.root = ""
        return True

    def alive(self) -> bool:
        try:
            return bool(self.launcher) and self.launcher.is_running()
        except Exception:
            return False

    def emulator_procs(self) -> list:
        import psutil
        skip = {n.lower() for n in self.cfg.get("never_suspend", [])}
        try:
            kids = self.launcher.children(recursive=True) if self.launcher else []
        except psutil.Error:
            return []
        return [k for k in kids if self._name(k) not in skip]

    @staticmethod
    def _name(p):
        try:
            return p.name().lower()
        except Exception:
            return ""

    def windows(self) -> list:
        pids = {p.pid for p in self.emulator_procs()}
        if self.launcher:
            pids.add(self.launcher.pid)
        return windows_of(pids)

    def suspend(self):
        for p in self.emulator_procs():
            try:
                p.suspend()
                self.suspended.append(p)
            except Exception as exc:
                log.info("could not freeze %s: %s", self._name(p), exc)

    def resume(self):
        for p in reversed(self.suspended):
            try:
                p.resume()
            except Exception:
                pass
        self.suspended = []

    @property
    def emulator(self):
        return self.args.get("emulator", "")

    @property
    def core(self):
        return self.args.get("core", "")

    @property
    def rom(self):
        return self.args.get("rom", "")

    @property
    def rom_base(self):
        return PureWindowsPath(self.rom).stem if self.rom else ""

    @property
    def saves_dir(self):
        system = self.args.get("system", "")
        return os.path.join(self.root, "saves", system) if self.root and system else ""

    def quit(self, ra: RetroArch):
        import psutil
        self.resume()
        procs = self.emulator_procs()
        if (self.emulator or "").lower() in RETROARCH_IDS:
            try:
                ra.send("QUIT")
            except OSError:
                pass
        for hwnd in windows_of({p.pid for p in procs}):
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        _, alive = psutil.wait_procs(procs, timeout=6)
        for p in alive:
            log.info("force closing %s", self._name(p))
            try:
                p.terminate()
            except psutil.Error:
                pass
        psutil.wait_procs(alive, timeout=3)
        if self.launcher:
            try:
                self.launcher.wait(timeout=10)
            except Exception:
                pass


# --------------------------------------------------------------------------
# Image helpers (Pillow only - unit tested)
# --------------------------------------------------------------------------
def is_blank(im) -> bool:
    """True for black / near-empty captures (some fullscreen modes can't be captured)."""
    small = im.convert("L").resize((32, 18))
    data = list(small.getdata())
    return sum(data) / len(data) < 6


def make_background(shot, w: int, h: int, panel_w: int):
    """Blurred, darkened game frame with a darker panel on the left."""
    from PIL import Image, ImageEnhance, ImageFilter
    if shot is not None and not is_blank(shot):
        small = shot.convert("RGB").resize((max(1, w // 12), max(1, h // 12)), Image.BILINEAR)
        base = small.filter(ImageFilter.GaussianBlur(2)).resize((w, h), Image.BICUBIC)
        base = ImageEnhance.Brightness(base).enhance(0.45)
    else:
        grad = Image.linear_gradient("L").resize((w, h))
        base = Image.composite(Image.new("RGB", (w, h), (8, 10, 18)),
                               Image.new("RGB", (w, h), (28, 26, 54)), grad)
    fade = max(1, int(panel_w * 0.5))
    row = [215 if x < panel_w else max(70, 215 - (x - panel_w) * 145 // fade) for x in range(w)]
    mask = Image.new("L", (w, 1))
    mask.putdata(row)
    return Image.composite(Image.new("RGB", (w, h), (6, 8, 14)), base, mask.resize((w, h)))


def _round_mask(size, radius):
    from PIL import Image, ImageDraw
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius, fill=255)
    return mask


def cover_rounded(im, bw: int, bh: int, radius: int):
    """Fill the whole box (cropping the overflow) with rounded corners."""
    from PIL import Image, ImageOps
    out = ImageOps.fit(im.convert("RGB"), (bw, bh), Image.LANCZOS).convert("RGBA")
    out.putalpha(_round_mask((bw, bh), radius))
    return out


def contain_rounded(im, bw: int, bh: int, radius: int):
    """Whole image (box art is never cropped), scaled to fit, rounded corners."""
    from PIL import Image
    im = im.convert("RGB")
    scale = min(bw / im.width, bh / im.height)
    im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.LANCZOS)
    out = im.convert("RGBA")
    out.putalpha(_round_mask(im.size, radius))
    return out


def battery_bars(text: str) -> int:
    """0-3 filled bars for Empty/Low/Medium/Full, -1 for N/A."""
    return BATTERY_LEVELS.index(text) if text in BATTERY_LEVELS else -1


def round_rect(c, x1, y1, x2, y2, r, **kw):
    r = max(1, min(r, (x2 - x1) // 2, (y2 - y1) // 2))
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2,
           x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return c.create_polygon(pts, smooth=True, splinesteps=16, **kw)


# Xbox-style pad outline on a 100 x 70 grid, clockwise from the left shoulder.
PAD_OUTLINE = [(20, 9), (34, 4), (50, 7), (66, 4), (80, 9), (91, 19), (97, 38), (99, 56), (95, 67),
               (85, 67), (75, 53), (64, 47), (50, 48), (36, 47), (25, 53), (15, 67), (5, 67),
               (1, 56), (3, 38), (9, 19)]


def draw_pad(c, x, y, width, body, cutout):
    """Draws an Xbox-style controller silhouette with its top-left at (x, y)."""
    k = width / 100.0
    pts = [v for px, py in PAD_OUTLINE for v in (x + px * k, y + py * k)]
    c.create_polygon(pts, smooth=True, splinesteps=12, fill=body, outline="")

    def dot(cx, cy, r, fill):
        c.create_oval(x + (cx - r) * k, y + (cy - r) * k, x + (cx + r) * k, y + (cy + r) * k,
                      fill=fill, outline="")

    dot(29, 24, 7, cutout)            # left stick (top-left, Xbox layout)
    dot(62, 38, 7, cutout)            # right stick (bottom-right)
    for bx, by in ((73, 16), (79, 22), (73, 28), (67, 22)):
        dot(bx, by, 2.6, cutout)      # A B X Y
    c.create_rectangle(x + 34 * k, y + 36.5 * k, x + 44 * k, y + 39.5 * k, fill=cutout, outline="")
    c.create_rectangle(x + 37.5 * k, y + 33 * k, x + 40.5 * k, y + 43 * k, fill=cutout, outline="")  # d-pad
    dot(50, 16, 3.2, cutout)          # guide button


# --------------------------------------------------------------------------
# The menu window
# --------------------------------------------------------------------------
ITEMS = [("resume", "Resume"), ("save", "Save State"), ("load", "Load State"),
         ("volume", "Volume"), ("aspect", "Aspect Ratio"), ("filters", "Filters"),
         ("restart", "Restart Game"),
         ("quit", "Quit Game")]
STICK = 16000
COLORS = {"bg": "#0b0f1a", "panel": "#1a2133", "panel2": "#2a3346", "text": "#f8fafc",
          "ink": "#0b0f1a", "dim": "#94a3b8", "faint": "#475569", "accent": "#ec4899",
          "ok": "#22c55e", "warn": "#f59e0b", "bad": "#ef4444"}
PANEL_W = 620   # left menu panel width at 1080p


class PauseMenuApp:
    def __init__(self, cfg: dict):
        import tkinter as tk
        self.tk = tk
        self.cfg = cfg
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        import tkinter.font as tkfont
        fams = set(tkfont.families(self.root))
        self.icon_font = next((n for n in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if n in fams), None)
        self.bg_img = None
        self.canvas = tk.Canvas(self.root, highlightthickness=0, bg=COLORS["bg"])
        self.canvas.pack(fill="both", expand=True)
        for key, fn in (("<Up>", lambda e: self.move(-1)), ("<Down>", lambda e: self.move(1)),
                        ("<Left>", lambda e: self.adjust(-1)), ("<Right>", lambda e: self.adjust(1)),
                        ("<Return>", lambda e: self.activate()), ("<Escape>", lambda e: self.back())):
            self.root.bind(key, fn)

        self.xi = XInput()
        try:
            self.retrobat_pads = RetroBatPads(Path(self.guess_root()), BUTTONS)
        except (OSError, AttributeError, ET.ParseError) as exc:
            self.retrobat_pads = None
            log.warning("Cannot read RetroBat controller mappings: %s", exc)
        self.detector = HoldDetector(combo_mask(cfg["open_buttons"]), int(cfg["hold_ms"]))
        self.session = GameSession(cfg)
        self.ra = RetroArch(cfg["retroarch_port"])
        self.volume = Volume()
        self.kb_vk = vk_for(cfg.get("keyboard_key", ""))
        self.kb_down = False
        self.results: queue.Queue = queue.Queue()

        self.menu_open = False
        self.closing = False
        self.need_release = False
        self.sel = 0
        self.quit_armed = False
        self.busy = False
        self.status = ""
        self.status_color = COLORS["dim"]
        self.vol = None
        self.info = {}
        self.image = None
        self.prev_hwnd = None
        self.last_packet: dict = {}
        self.last_active: dict = {}
        self.nav_held: dict = {}
        self.game_check_t = 0.0
        self.view = "main"           # main | save | load
        self.cards: list = []
        self.grid_sel = 0
        self.grid_top = 0
        self.overwrite_armed = None
        self.thumbs: dict = {}
        self.ra_slot = 0
        self.ra_slot_pid = None
        self.list_sel = 0
        self.aspect_current = "default"
        self.aspect_file = None
        self.aspect_choices: list = []
        self.aspect_mode = None          # "retroarch" | "standalone"
        self.aspect_name = None          # es_settings key for standalone emulators
        self.aspect_note = ""
        self.list_kind = "aspect"        # which list the "aspect" view shows: aspect | filters
        self.list_title = "Aspect Ratio"
        self.filter_mode = None          # "retroarch" | "standalone"
        self._states, self._states_pid, self.last_shot = None, None, None
        self.filter_armed = None
        self.restart_armed = False
        self.relaunching = False
        self.store_path = str(BASE_DIR / "es_overrides.json")
        self.es_store = load_store(self.store_path)
        self.es_store.update(RA_LAUNCH_SETTINGS)       # kept in place by sync_es_settings
        self.save_es_store()
        self.es_sync_t = 0.0
        self.es_mtime = None
        self.slide = 0.0
        self.fading_out = False
        self.anim_done = None
        self.game_running = False
        self.last_draw = 0.0
        self.root.after(200, self.tick)
        log.info("Started. Open with %s held %sms or %s", cfg["open_buttons"], cfg["hold_ms"],
                 cfg.get("keyboard_key") or "no key")

    # ---------------- input ----------------
    def poll_pads(self, now):
        pads = {}
        for i in range(4):
            st = self.xi.state(i)
            if st is None:
                self.last_packet.pop(i, None)
                continue
            g = st.Gamepad
            b = g.wButtons
            if g.sThumbLY > STICK: b |= BUTTONS["DPAD_UP"]
            if g.sThumbLY < -STICK: b |= BUTTONS["DPAD_DOWN"]
            if g.sThumbLX < -STICK: b |= BUTTONS["DPAD_LEFT"]
            if g.sThumbLX > STICK: b |= BUTTONS["DPAD_RIGHT"]
            pads[i] = b
            if self.last_packet.get(i) != st.dwPacketNumber:
                if i in self.last_packet:
                    self.last_active[i] = now
                self.last_packet[i] = st.dwPacketNumber
        if self.retrobat_pads:
            mapped = self.retrobat_pads.poll(now)
            for i in list(self.last_packet):
                if i >= 4 and i not in mapped:
                    self.last_packet.pop(i)
                    self.last_active.pop(i, None)
            for i, mask in mapped.items():
                if i in self.last_packet and mask != self.last_packet[i]:
                    self.last_active[i] = now
                self.last_packet[i] = mask
            pads.update(mapped)
        return pads

    def key_edge(self):
        if not self.kb_vk:
            return False
        down = bool(user32.GetAsyncKeyState(self.kb_vk) & 0x8000)
        edge = down and not self.kb_down
        self.kb_down = down
        return edge

    def tick(self):
        try:
            now = time.monotonic()
            pads = self.poll_pads(now)
            if now - self.game_check_t > 1.0:
                self.game_check_t = now
                self.game_running = self.session.find_launcher()[0] is not None
            self.drain_results()
            if not self.menu_open and self.es_store and now - self.es_sync_t > 5.0:
                self.es_sync_t = now
                self.sync_es_settings()
            if not self.menu_open:
                key = self.key_edge()
                held = self.detector.update(pads if self.game_running else {}, now)
                if self.game_running and (held or key) and not self.relaunching:
                    self.open_menu()
            else:
                self.menu_input(pads, now)
                if not self.session.alive():
                    self.finish_close(resume=False)
                elif now - self.last_draw > 0.25:
                    self.redraw()
        except Exception:
            log.exception("tick failed")
        self.root.after(16 if self.menu_open else 33, self.tick)

    def menu_input(self, pads, now):
        combined = 0
        for b in pads.values():
            combined |= b
        if self.closing:
            if (combined == 0 or now - self.close_t > 1.0) and not self.fading_out:
                self.finish_close()
            return
        if self.need_release:
            if combined == 0:
                self.need_release = False
            return
        for name, step, fn in (("DPAD_UP", -1, self.move), ("DPAD_DOWN", 1, self.move),
                               ("DPAD_LEFT", -1, self.adjust), ("DPAD_RIGHT", 1, self.adjust)):
            if combined & BUTTONS[name]:
                t0, last = self.nav_held.get(name, (None, None))
                if t0 is None:
                    self.nav_held[name] = (now, now)
                    fn(step)
                elif now - t0 > 0.4 and now - last > 0.12:
                    self.nav_held[name] = (t0, now)
                    fn(step)
            else:
                self.nav_held.pop(name, None)
        for name, fn in (("A", self.activate), ("B", self.back),
                         ("START", self.request_close), ("BACK", self.request_close)):
            pressed = bool(combined & BUTTONS[name])
            if pressed and not self.nav_held.get(name):
                fn()
            self.nav_held[name] = pressed

    # ---------------- open / close ----------------
    def open_menu(self):
        if not self.session.refresh():
            return
        a = self.session.args
        gi = read_game_info(a.get("gameinfo", ""), self.session.rom)
        self.info = {
            "name": gi["name"] or clean_title(self.session.rom),
            "image": gi["image"],
            "system": system_fullname(self.session.root, a.get("system", "")),
            "emulator": emulator_name(self.session.emulator, self.session.core),
        }
        self.prev_hwnd = user32.GetForegroundWindow()
        x, y, w, h = monitor_rect(self.prev_hwnd)
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.prepare_visuals(x, y, w, h)
        self.vol = self.volume.get()
        self.view, self.thumbs = "main", {}
        if self.session.launcher.pid != self.ra_slot_pid:     # new game: read RetroArch's starting slot
            self.ra_slot_pid = self.session.launcher.pid
            settings = es_file(self.session.root, "es_settings.cfg")
            if read_es_setting(settings, "global.retroarch.state_slot") == "0":
                self.ra_slot = 0          # RetroBat started RetroArch on slot 0
            else:                         # not in place yet (first run): best guess, safety net covers it
                cfg_path = os.path.join(self.session.root, "emulators", "retroarch", "retroarch.cfg")
                try:
                    self.ra_slot = int(read_cfg_value(cfg_path, "state_slot") or 0)
                except ValueError:
                    self.ra_slot = 0
        self.sel, self.quit_armed, self.busy = 0, False, False
        self.restart_armed = False
        self.set_status("")
        self.menu_open, self.closing, self.need_release = True, False, True
        self.nav_held = {}
        self.set_alpha(0.0)
        self.slide = -60.0
        self.root.deiconify()
        self.root.lift()
        self.root.update_idletasks()
        me = user32.GetAncestor(self.root.winfo_id(), 2) or self.root.winfo_id()
        # Games (and RetroBat's bezel window) may be "always on top": push them behind us.
        self.demoted = []
        for hwnd in self.session.windows():
            if is_topmost(hwnd):
                set_topmost(hwnd, False)
                self.demoted.append(hwnd)
        set_topmost(me, True, activate=True)
        force_foreground(me)
        self.root.focus_force()
        self.animate(opening=True)
        # Give the emulator a moment to react to losing focus before freezing it.
        self.root.after(250, self.freeze_after_open)
        log.info("Menu opened: %s / %s / %s", self.info["name"], self.info["system"], self.info["emulator"])

    def freeze_after_open(self):
        if self.menu_open and not self.closing and not self.busy:
            self.session.suspend()
            me = user32.GetAncestor(self.root.winfo_id(), 2) or self.root.winfo_id()
            set_topmost(me, True, activate=True)
            log.info("Game frozen; windows moved behind menu: %d", len(getattr(self, "demoted", [])))

    def request_close(self):
        if self.busy:
            return
        self.closing = True
        self.close_t = time.monotonic()

    ANIM_MS = 160

    def set_alpha(self, a):
        try:
            self.root.attributes("-alpha", max(0.0, min(1.0, a)))
        except Exception:
            pass

    def animate(self, opening, done=None):
        """Fade (and slide the menu panel) in or out over ANIM_MS."""
        self.anim_start, self.anim_opening, self.anim_done = time.monotonic(), opening, done
        self._anim_step()

    def _anim_step(self):
        t = min(1.0, (time.monotonic() - self.anim_start) * 1000.0 / self.ANIM_MS)
        e = 1 - (1 - t) ** 3                       # ease-out
        a = e if self.anim_opening else 1 - e
        self.set_alpha(a)
        self.slide = (1 - a) * -60.0
        self.redraw()
        if t < 1.0:
            self.root.after(12, self._anim_step)
        elif self.anim_done:
            done, self.anim_done = self.anim_done, None
            done()

    def finish_close(self, resume=True):
        if not resume:
            self._close_now(False)
            return
        if self.fading_out:
            return
        self.fading_out = True
        self.animate(opening=False, done=lambda: self._close_now(True))

    def _close_now(self, resume=True):
        self.fading_out = False
        self.menu_open = self.closing = False
        self.root.withdraw()
        if resume:
            self.session.resume()
            for hwnd in getattr(self, "demoted", []):
                set_topmost(hwnd, True)
            if self.prev_hwnd:
                if user32.IsIconic(self.prev_hwnd):
                    user32.ShowWindow(self.prev_hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(self.prev_hwnd)
            self.demoted = []
        else:
            self.session.suspended = []
        self.detector.update({}, time.monotonic())
        log.info("Menu closed")

    # ---------------- actions ----------------
    GRID_COLS = 3

    def move(self, step):
        if self.busy:
            return
        if self.view == "aspect":
            self.list_sel = (self.list_sel + step) % max(1, len(self.aspect_choices))
            self.filter_armed = None
            self.set_status("")
            self.redraw()
            return
        if self.view != "main":
            self.grid_move(step * self.GRID_COLS)
            return
        self.sel = (self.sel + step) % len(ITEMS)
        self.quit_armed = self.restart_armed = False
        self.redraw()

    def grid_move(self, step):
        if not self.cards:
            return
        new = self.grid_sel + step
        if 0 <= new < len(self.cards):
            self.grid_sel = new
        elif step in (1, -1):
            self.grid_sel = max(0, min(len(self.cards) - 1, new))
        self.overwrite_armed = None
        self.set_status("")
        self.redraw()

    def back(self):
        if self.busy:
            return
        if self.view != "main":
            self.view = "main"
            self.set_status("")
            self.redraw()
        else:
            self.request_close()

    def emulator_dir(self):
        names = {"pcsx2": ("pcsx2",), "dolphin": ("dolphin",), "dolphin-triforce": ("dolphin",)}
        want = names.get(self.session.emulator.lower(), ())
        for p in self.session.emulator_procs():
            try:
                if any(w in p.name().lower() for w in want):
                    return os.path.dirname(p.exe())
            except Exception:
                continue
        guess = {"pcsx2": "pcsx2", "dolphin": "dolphin-emu", "dolphin-triforce": "dolphin-triforce"}
        d = os.path.join(self.session.root, "emulators", guess.get(self.session.emulator.lower(), ""))
        return d if os.path.isdir(d) else None

    def focus_emulator(self):
        best, area = None, 0
        for hwnd in self.session.windows():
            r = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(r)):
                a = (r.right - r.left) * (r.bottom - r.top)
                if a > area:
                    best, area = hwnd, a
        if best:
            force_foreground(best)
            time.sleep(0.15)

    def refocus_menu(self):
        try:
            me = user32.GetAncestor(self.root.winfo_id(), 2) or self.root.winfo_id()
            set_topmost(me, True, activate=True)
            force_foreground(me)
            self.root.focus_force()
        except Exception as exc:
            log.info("refocus failed: %s", exc)

    def standalone_states(self):
        pid = self.session.launcher.pid
        if self._states is not None and self._states_pid == pid:
            return self._states
        d = self.emulator_dir()
        if not d:
            return None
        if self.session.emulator.lower() == "pcsx2":
            st = Pcsx2States(d)
        else:
            st = DolphinStates(d, self.session.rom, press_key, self.focus_emulator)
        self._states, self._states_pid = st, pid
        log.info("%s save states: folder %s", st.name, st.dir)
        return st

    def open_slots(self, kind):
        if save_support(self.session.emulator) == "standalone":
            st = self.standalone_states()
            if st is None:
                self.set_status(f"Couldn't find {emulator_name(self.session.emulator)}'s folder.", COLORS["warn"])
                return
            self.session.resume()                 # the emulator must run to answer
            try:
                problem = st.ready()
            finally:
                if self.menu_open and not self.busy:
                    self.session.suspend()
            if problem:
                self.set_status(problem, COLORS["warn"])
                return
            saves = st.list()
        else:
            saves = list_saves(self.session.saves_dir, self.session.rom_base)
        if kind == "load" and not saves:
            self.set_status("No saves for this game yet.", COLORS["warn"])
            return
        self.view = kind
        self.cards = ([{"new": True}] if kind == "save" else []) + saves
        self.grid_sel = self.grid_top = 0
        self.overwrite_armed = None
        self.set_status("Choose a slot." if kind == "save" else "Choose a save to load.")

    def open_aspect(self):
        emu = self.session.emulator
        if save_support(emu) == "retroarch":
            feat = aspect_feature(es_file(self.session.root, "es_features.cfg"), emu) or {"choices": []}
            have = {v for v, _ in feat["choices"]}
            self.aspect_mode = "retroarch"
            self.aspect_name = es_game_key(self.session.args.get("system", ""), self.session.rom, "ratio")
            self.aspect_choices = [("default", "Default (RetroBat setting)", None)] + \
                [(v, label, v) for v, label in RA_ASPECT_CHOICES if not have or v in have]
            cur = read_es_setting(es_file(self.session.root, "es_settings.cfg"), self.aspect_name)
            self.aspect_current = "default" if cur is None else cur
            self.aspect_note = "The game restarts with the new shape, right where you left off."
        else:
            feat = aspect_feature(es_file(self.session.root, "es_features.cfg"), emu)
            if not feat:
                self.set_status(feature_message("aspect", emu, self.session.core), COLORS["warn"])
                return
            self.aspect_mode = "standalone"
            self.aspect_name = es_game_key(self.session.args.get("system", ""), self.session.rom, feat["key"])
            self.aspect_choices = [("default", "Default (RetroBat setting)", None)] + \
                                  [(v, label, v) for v, label in feat["choices"]]
            cur = read_es_setting(es_file(self.session.root, "es_settings.cfg"), self.aspect_name)
            self.aspect_current = "default" if cur is None else cur
            self.aspect_note = (f"{emulator_name(emu)} restarts the game to change shape. "
                                "Save in-game first - unsaved progress is lost.")
        keys = [k for k, _, _ in self.aspect_choices]
        self.list_sel = keys.index(self.aspect_current) if self.aspect_current in keys else 0
        self.view = "aspect"
        self.list_kind, self.list_title = "aspect", "Aspect Ratio"
        self.set_status(self.aspect_note, COLORS["warn"] if self.aspect_mode == "standalone" else None)

    def open_filters(self):
        emu, root = self.session.emulator, self.session.root
        system, rom = self.session.args.get("system", ""), self.session.rom
        settings = es_file(root, "es_settings.cfg")
        if save_support(emu) == "retroarch":
            cfg_path = os.path.join(root, "emulators", "retroarch", "retroarch.cfg")
            choices = ra_filter_choices(root, system, read_cfg_value(cfg_path, "video_driver") or "")
            if not choices:
                self.set_status("No RetroArch filters found in emulators\\retroarch\\shaders.", COLORS["warn"])
                return
            self.filter_mode = "retroarch"
            note = "Changes straight away and is remembered for this game."
        elif emulator_has_feature(es_file(root, "es_features.cfg"), emu, "shaderset") and \
                read_es_setting(settings, "global.reshade") not in ("own", "disabled") and \
                standalone_filter_choices(root, system, emu, self.session.core):
            choices = standalone_filter_choices(root, system, emu, self.session.core)
            self.filter_mode = "standalone"
            note = (f"{emulator_name(emu)} restarts the game to change filter. "
                    "Save in-game first - unsaved progress is lost.")
        else:
            self.set_status(feature_message("filters", emu, self.session.core), COLORS["warn"])
            return
        self.aspect_choices = [("default", "Default (RetroBat setting)", None)] + choices
        game_set = read_es_setting(settings, es_game_key(system, rom, "shaderset")) is not None or \
            read_es_setting(settings, es_game_key(system, rom, "smooth")) is not None
        cur = current_filter(settings, system, rom) if game_set else "default"
        if getattr(self, "filter_live", None) and self.filter_live[0] == self.session.launcher.pid:
            cur = self.filter_live[1]                        # what we switched to during this game
        self.aspect_current = cur
        keys = [k for k, _, _ in self.aspect_choices]
        self.list_sel = keys.index(cur) if cur in keys else 0
        self.filter_armed = None
        self.view = "aspect"
        self.list_kind, self.list_title = "filters", "Filters"
        self.set_status(note, COLORS["warn"] if self.filter_mode == "standalone" else None)

    def filter_activate(self):
        key, label, payload = self.aspect_choices[self.list_sel]
        session = self.session
        system, rom = session.args.get("system", ""), session.rom
        settings = es_file(session.root, "es_settings.cfg")
        if key == self.aspect_current:
            self.set_status(f"Already using {label}.")
            return
        if self.filter_mode == "standalone" and self.filter_armed != key:
            self.filter_armed = key
            self.set_status(f"Press A again to restart with {label}. Unsaved progress will be lost.", COLORS["warn"])
            return
        try:
            for name, value in filter_settings(system, rom, key).items():
                write_es_setting(settings, name, value)
                if value is None:
                    self.es_store.pop(name, None)
                else:
                    self.es_store[name] = value
        except Exception as exc:
            log.exception("could not write %s", settings)
            self.set_status(f"Could not save the setting: {exc}", COLORS["warn"])
            return
        self.save_es_store()
        self.es_mtime = None
        if self.filter_mode == "retroarch":
            path = payload
            if key == "default":                             # what RetroBat would use without the game setting
                fallback = current_filter(settings, system, rom)
                path = next((p for k, _, p in self.aspect_choices if k == fallback and p), None) or \
                    next((p for k, _, p in self.aspect_choices if k == FILTER_OFF[0]), None)
            log.info("Filter -> %s: SET_SHADER %s", label, path)
            if path:
                ra_log = es_file(session.root, "es_launch_stdout.log")
                try:
                    start = os.path.getsize(ra_log)
                except OSError:
                    start = 0
                self.ra.send("SET_SHADER " + path)
                threading.Thread(target=lambda: log.info("Filter %s: RetroArch log says %s", label,
                                                         ra_shader_result(ra_log, start) or "nothing (no reply)"),
                                 daemon=True).start()
            self.filter_live = (session.launcher.pid, key)
            self.set_status(f"Filter: {label}", COLORS["ok"])
            self.request_close()                             # let the game run so the new look shows
            return
        ra = self.ra
        log.info("Filter -> %s via RetroBat restart (%s)", label, payload)
        self._start_relaunch("filters", lambda: relaunch_game(
            lambda: session.quit(ra), lambda: es_launch(rom),
            f"Filter set to {label}; game restarted.",
            f"Filter set to {label}. Start the game again from RetroBat."))

    def _start_relaunch(self, what, job):
        """Hide the menu, let the game run, and do the close/relaunch on a worker thread."""
        self.busy = self.relaunching = True
        self.session.resume()
        self.menu_open = self.closing = False
        self.view = "main"
        self.root.withdraw()

        def work():
            try:
                res = job()
            except Exception as exc:
                log.exception("%s failed", what)
                res = ("error", f"Failed: {exc}", self.ra_slot)
            self.results.put((what, res))

        threading.Thread(target=work, daemon=True).start()

    def aspect_activate(self):
        key, label, payload = self.aspect_choices[self.list_sel]
        if key == self.aspect_current:
            self.set_status(f"Already using {label}.")
            return
        session, ra, rom = self.session, self.ra, self.session.rom
        settings = es_file(session.root, "es_settings.cfg")
        name = self.aspect_name

        def apply_setting():
            write_es_setting(settings, name, payload)
            if payload is None:
                self.es_store.pop(name, None)
            else:
                self.es_store[name] = payload
            self.save_es_store()
            self.es_mtime = None

        if self.aspect_mode == "retroarch":
            log.info("Aspect -> %s: %s = %s (RetroArch, keeps your place)", label, name, payload)
            self._start_relaunch("aspect", lambda: apply_aspect_retroarch(
                ra, self.ra_slot, session.saves_dir, session.rom_base, apply_setting, label,
                quit_game=lambda: session.quit(ra), launch_game=lambda: es_launch(rom)))
            return
        try:
            apply_setting()
        except Exception as exc:
            log.exception("could not write %s", settings)
            self.set_status(f"Could not save the setting: {exc}", COLORS["warn"])
            return
        log.info("Aspect -> %s: %s = %s", label, name, payload)
        self._start_relaunch("aspect", lambda: relaunch_game(
            lambda: session.quit(ra), lambda: es_launch(rom),
            f"Aspect set to {label}; game restarted.",
            f"Aspect set to {label}. Start the game again from RetroBat."))

    def save_es_store(self):
        try:
            save_store(self.store_path, self.es_store)
        except OSError as exc:
            log.info("could not save %s: %s", self.store_path, exc)

    def sync_es_settings(self):
        settings = es_file(self.session.root or self.guess_root(), "es_settings.cfg")
        if not settings:
            return
        try:
            mtime = os.path.getmtime(settings)
        except OSError:
            return
        if mtime == self.es_mtime:
            return
        try:
            store, restored = resync_es_settings(settings, self.es_store)
        except Exception as exc:
            log.info("es_settings sync failed: %s", exc)
            return
        if restored:
            log.info("Put back %d menu setting(s) RetroBat had dropped from es_settings.cfg", restored)
        if store != self.es_store:
            self.es_store = store
            self.save_es_store()
        try:
            self.es_mtime = os.path.getmtime(settings)
        except OSError:
            self.es_mtime = None

    def guess_root(self):
        if self.cfg.get("retrobat_root"):
            return self.cfg["retrobat_root"]
        return str(BASE_DIR.parent) if (BASE_DIR.parent / "emulationstation").is_dir() else ""

    def grid_activate(self):
        if not self.cards:
            return
        card = self.cards[self.grid_sel]
        standalone = save_support(self.session.emulator) == "standalone"
        run = self.run_standalone if standalone else self.run_retroarch
        if self.view == "load":
            run("load", card["slot"])
        elif card.get("new"):
            used = [c for c in self.cards if not c.get("new")]
            run("save", free_or_oldest_slot(used) if standalone else next_free_slot(used))
        elif self.overwrite_armed == card["slot"]:
            run("save", card["slot"])
        else:
            self.overwrite_armed = card["slot"]
            self.set_status(f"Press A again to overwrite slot {card['slot']}.", COLORS["warn"])

    def adjust(self, step):
        if self.view == "aspect":
            if step < 0 and not self.busy:
                self.back()
            return
        if self.view != "main":
            if self.busy:
                return
            if step < 0 and self.grid_sel % self.GRID_COLS == 0:
                self.back()                    # the menu is on the left, so Left goes back to it
            else:
                self.grid_move(step)
            return
        if step > 0 and ITEMS[self.sel][0] in self.SUBMENU:
            self.activate()                    # Right opens a sub-menu
            return
        if ITEMS[self.sel][0] == "volume" and self.vol is not None:
            self.vol = max(0, min(100, self.vol + step * int(self.cfg["volume_step"])))
            self.volume.set(self.vol)
            self.redraw()

    def activate(self):
        if self.busy:
            return
        if self.view == "aspect":
            if self.list_kind == "filters":
                self.filter_activate()
            else:
                self.aspect_activate()
            self.redraw()
            return
        if self.view != "main":
            self.grid_activate()
            self.redraw()
            return
        key = ITEMS[self.sel][0]
        emu, core = self.session.emulator, self.session.core
        ra = save_support(emu) == "retroarch"
        if key != "quit":
            self.quit_armed = False
        if key != "restart":
            self.restart_armed = False
        if key == "resume":
            self.request_close()
        elif key in ("save", "load"):
            if save_support(emu) == "standalone":
                self.open_slots(key)
            elif not ra:
                self.set_status(feature_message(key, emu, core), COLORS["warn"])
            elif core_supports_states(self.session.root, core) is False:
                self.set_status(f"{emulator_name(emu, core)} does not support saving.", COLORS["warn"])
            else:
                self.open_slots(key)
        elif key == "volume":
            self.set_status("Use left / right to change the volume.")
        elif key == "aspect":
            self.open_aspect()        # handles RetroArch, standalone, and "not supported"
        elif key == "filters":
            self.open_filters()
        elif key == "restart":
            if ra:
                self.session.resume()
                self.ra.send("RESET")
                self.request_close()
            elif not self.restart_armed:
                self.restart_armed = True
                self.set_status("Press A again to restart. Unsaved progress will be lost.", COLORS["warn"])
            else:
                session, rom, ra_ = self.session, self.session.rom, self.ra
                log.info("Restart via RetroBat: %s", rom)
                self._start_relaunch("restart", lambda: relaunch_game(
                    lambda: session.quit(ra_), lambda: es_launch(rom), "Game restarted.",
                    "Game closed. Start it again from RetroBat."))
        elif key == "quit":
            if not self.quit_armed:
                self.quit_armed = True
                self.set_status("Press A again to quit. Unsaved progress will be lost.", COLORS["warn"])
            else:
                self.do_quit()
        self.redraw()

    def run_retroarch(self, what, slot):
        self.busy = True
        self.set_status("Saving..." if what == "save" else "Loading...")
        self.redraw()
        self.session.resume()          # RetroArch must run to answer; it stays paused while unfocused
        saves, base, current = self.session.saves_dir, self.session.rom_base, self.ra_slot

        def work():
            try:
                if what == "save":
                    res = ra_save_slot(self.ra, current, slot, saves, base)
                else:
                    res = ra_load_slot(self.ra, slot) + (current,)
            except Exception as exc:
                log.exception("RetroArch %s failed", what)
                res = ("error", f"Failed: {exc}", current)
            self.results.put((what, res))

        threading.Thread(target=work, daemon=True).start()

    def run_standalone(self, what, slot):
        st = self.standalone_states()
        self.busy = True
        self.set_status("Saving..." if what == "save" else "Loading...")
        self.redraw()
        self.session.resume()
        shot = self.last_shot

        def work():
            try:
                kind, msg = st.save(slot, shot) if what == "save" else st.load(slot)
            except OSError as exc:
                kind, msg = "error", f"{st.name} stopped answering ({exc})."
            except Exception as exc:
                log.exception("%s %s failed", st.name, what)
                kind, msg = "error", f"Failed: {exc}"
            got = getattr(st, "slot", slot) if isinstance(st, DolphinStates) and what == "save" else slot
            self.results.put((what + "_sa", (kind, msg, got)))

        threading.Thread(target=work, daemon=True).start()

    def drain_results(self):
        try:
            what, (kind, msg, slot_now) = self.results.get_nowait()
        except queue.Empty:
            return
        self.busy = False
        if what.endswith("_sa"):                     # PCSX2 / Dolphin
            what = what[:-3]
            log.info("%s -> %s: %s", what, kind, msg)
            self.refocus_menu()
            if what == "load" and kind == "ok":
                self.set_status(msg, COLORS["ok"])
                self.request_close()
                return
            if self.menu_open:
                self.session.suspend()
            if what == "save" and kind == "ok":
                self.open_slots("save")
                for i, c in enumerate(self.cards):
                    if c.get("slot") == slot_now:
                        self.grid_sel = i
            self.set_status(msg, COLORS["ok"] if kind == "ok" else COLORS["warn"])
            self.redraw()
            return
        self.ra_slot = slot_now
        log.info("%s -> %s: %s (RetroArch slot now %s)", what, kind, msg, slot_now)
        if what in ("aspect", "restart", "filters"):
            self.relaunching = False
            self.ra_slot_pid = None        # new RetroArch process: re-read its slot next time
            return
        if what == "load" and kind == "ok":
            self.set_status(msg, COLORS["ok"])
            self.request_close()
            return
        if self.menu_open:
            self.session.suspend()
        if what == "save" and kind == "ok":
            self.open_slots("save")
            for i, c in enumerate(self.cards):
                if c.get("slot") == slot_now:
                    self.grid_sel = i
        self.set_status(msg, COLORS["ok"] if kind == "ok" else COLORS["warn"])
        self.redraw()

    def do_quit(self):
        self.busy = True
        self.set_status("Closing game...")
        self.redraw()
        session, ra = self.session, self.ra

        def work():
            try:
                session.quit(ra)
            except Exception:
                log.exception("quit failed")

        self.menu_open = self.closing = False
        self.root.withdraw()
        threading.Thread(target=work, daemon=True).start()
        self.busy = False

    def set_status(self, text, color=None):
        self.status = text
        self.status_color = color or COLORS["dim"]

    # ---------------- drawing ----------------
    ICONS = {"resume": "\ue768", "save": "\ue74e", "load": "\ue81c", "volume": "\ue767",
             "aspect": "\ue799", "filters": "\ue790", "restart": "\ue72c", "quit": "\ue7e8", "pad": "\ue7fc"}
    SUBMENU = {"save", "load", "aspect", "filters"}

    def prepare_visuals(self, x, y, w, h):
        """Captures the game frame for the background and prepares box art (before the menu shows)."""
        self.bg_img, self.image, self.thumbs = None, None, {}
        s = h / 1080.0
        try:
            from PIL import Image, ImageGrab, ImageTk
        except Exception as exc:
            log.info("Pillow missing (%s) - plain background", exc)
            return
        shot = None
        try:
            shot = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)
        except Exception as exc:
            log.info("screen capture failed (%s)", exc)
        self.last_shot = shot
        try:
            self.bg_img = ImageTk.PhotoImage(make_background(shot, w, h, int(PANEL_W * s)))
        except Exception as exc:
            log.info("background failed (%s)", exc)
        path = self.info.get("image")
        if path:
            try:
                self.image = ImageTk.PhotoImage(contain_rounded(Image.open(path), int(340 * s), int(440 * s), int(18 * s)))
            except Exception as exc:
                log.info("box art not shown (%s)", exc)

    def thumb(self, path, mtime, bw, bh, radius):
        key = (path, mtime, bw, bh)
        if key not in self.thumbs:
            img = None
            try:
                from PIL import Image, ImageTk
                img = ImageTk.PhotoImage(cover_rounded(Image.open(path), bw, bh, radius))
            except Exception as exc:
                log.info("thumbnail not shown (%s)", exc)
            self.thumbs[key] = img
        return self.thumbs[key]

    def redraw(self):
        self.last_draw = time.monotonic()
        c = self.canvas
        c.delete("all")
        w = self.root.winfo_width() or 1920
        h = self.root.winfo_height() or 1080
        s = h / 1080.0
        f = lambda size, weight="normal": ("Segoe UI", max(8, int(size * s)), weight)
        m, P = int(64 * s + self.slide * s), int(PANEL_W * s)
        if self.bg_img:
            c.create_image(0, 0, anchor="nw", image=self.bg_img)
        else:
            c.create_rectangle(0, 0, w, h, fill=COLORS["bg"], outline="")
            c.create_rectangle(0, 0, P, h, fill="#06080e", outline="")
        c.create_text(m, int(60 * s), anchor="nw", text="PAUSED", fill=COLORS["accent"], font=f(18, "bold"))
        c.create_text(w - m, int(52 * s), anchor="ne", text=time.strftime("%H:%M"),
                      fill=COLORS["text"], font=f(30))
        self.draw_menu(c, s, f, m, P)
        if self.view == "main":
            self.draw_now_playing(c, w, h, s, f, P)
        elif self.view == "aspect":
            self.draw_aspect(c, w, h, s, f, P)
        else:
            self.draw_grid(c, w, h, s, f, P)
        self.draw_footer(c, w, h, s, f, m)

    def draw_menu(self, c, s, f, m, P):
        focused = self.view == "main"
        ra = save_support(self.session.emulator) == "retroarch"
        y, row = int(170 * s), int(78 * s)
        for i, (key, label) in enumerate(ITEMS):
            sel = i == self.sel
            mid = y + (row - int(12 * s)) // 2
            if sel:
                round_rect(c, m - int(22 * s), y, P - int(36 * s), y + row - int(12 * s), int(20 * s),
                           fill=COLORS["text"] if focused else COLORS["panel2"], outline="")
            fg = COLORS["ink"] if (sel and focused) else (COLORS["text"] if (sel or focused) else COLORS["dim"])
            tx = m
            if self.icon_font:
                c.create_text(m + int(12 * s), mid, anchor="w", text=self.ICONS[key], fill=fg,
                              font=(self.icon_font, max(8, int(24 * s))))
                tx = m + int(64 * s)
            c.create_text(tx, mid, anchor="w", text=label, fill=fg, font=f(26, "bold" if sel else "normal"))
            right = P - int(66 * s)
            if key == "volume":
                if self.vol is None:
                    c.create_text(right, mid, anchor="e", text="N/A", fill=fg, font=f(22))
                else:
                    seg_w, seg_h, gap = int(11 * s), int(24 * s), int(5 * s)
                    on = round(self.vol / 10)
                    for n in range(10):
                        x1 = right - (10 - n) * (seg_w + gap) + gap
                        lit = n < on
                        color = (COLORS["ink"] if lit else "#9aa3b2") if (sel and focused) else \
                                (COLORS["text"] if lit else COLORS["faint"])
                        c.create_rectangle(x1, mid - seg_h // 2, x1 + seg_w, mid + seg_h // 2, fill=color, outline="")
            elif key in self.SUBMENU and ra:
                c.create_text(right, mid, anchor="e", text="\u203a", fill=fg, font=f(34, "bold"))
            y += row

    def draw_now_playing(self, c, w, h, s, f, P):
        x, y = P + int(90 * s), int(170 * s)
        c.create_text(x, y, anchor="nw", text="NOW PLAYING", fill=COLORS["dim"], font=f(16, "bold"))
        y += int(44 * s)
        tx, ty = x, y
        if self.image:
            c.create_image(x, y, anchor="nw", image=self.image)
            tx = x + self.image.width() + int(48 * s)
            ty = y + int(8 * s)
        width = max(200, w - tx - int(80 * s))
        title = c.create_text(tx, ty, anchor="nw", text=self.info.get("name", ""), fill=COLORS["text"],
                              font=f(46, "bold"), width=width)
        ty = c.bbox(title)[3] + int(26 * s)
        c.create_text(tx, ty, anchor="nw", text=self.info.get("system", ""), fill=COLORS["dim"], font=f(26))
        ty += int(56 * s)
        chip = c.create_text(tx + int(18 * s), ty + int(22 * s), anchor="w", text=self.info.get("emulator", ""),
                             fill=COLORS["text"], font=f(18))
        bx = c.bbox(chip)
        pill = round_rect(c, tx, ty, bx[2] + int(18 * s), ty + int(44 * s), int(22 * s),
                          fill=COLORS["panel2"], outline="")
        c.tag_lower(pill, chip)
        self.draw_controllers(c, w, h, s, f, x)

    def draw_controllers(self, c, w, h, s, f, x):
        y = h - int(330 * s)
        c.create_text(x, y, anchor="nw", text="CONTROLLERS", fill=COLORS["dim"], font=f(16, "bold"))
        y += int(40 * s)
        cw, ch, gap = int(300 * s), int(96 * s), int(20 * s)
        now = time.monotonic()
        pads = sorted(self.last_packet)
        if not pads:
            c.create_text(x, y, anchor="nw", text="No controllers found", fill=COLORS["dim"], font=f(22))
            return
        for n, i in enumerate(pads):
            cx = x + n * (cw + gap)
            if cx + cw > w - int(40 * s):
                break
            active = now - self.last_active.get(i, -99) < 1.5
            round_rect(c, cx, y, cx + cw, y + ch, int(18 * s), fill=COLORS["panel"],
                       outline=COLORS["ok"] if active else COLORS["panel"], width=max(2, int(3 * s)))
            lx = cx + int(20 * s)
            draw_pad(c, lx, y + int(19 * s), int(44 * s), COLORS["ok"] if active else COLORS["dim"], COLORS["panel"])
            lx += int(58 * s)
            c.create_text(lx, y + int(34 * s), anchor="w", text=f"Controller {n + 1}",
                          fill=COLORS["text"], font=f(20, "bold" if active else "normal"))
            bat = battery_text(*(self.xi.battery(i) or (None, None))) if i < 4 else "N/A"
            bars = battery_bars(bat)
            bx, by, bw, bh = cx + int(20 * s), y + int(58 * s), int(40 * s), int(20 * s)
            c.create_rectangle(bx, by, bx + bw, by + bh, outline=COLORS["dim"], width=max(1, int(2 * s)))
            c.create_rectangle(bx + bw, by + bh // 3, bx + bw + int(4 * s), by + 2 * bh // 3,
                               fill=COLORS["dim"], outline="")
            if bars > 0:
                col = COLORS["ok"] if bars >= 2 else COLORS["warn"]
                seg = (bw - int(8 * s)) // 3
                for k in range(bars):
                    sx = bx + int(3 * s) + k * (seg + int(1 * s))
                    c.create_rectangle(sx, by + int(3 * s), sx + seg - int(1 * s), by + bh - int(3 * s),
                                       fill=col, outline="")
            elif bars == 0:
                c.create_rectangle(bx + int(3 * s), by + int(3 * s), bx + int(7 * s), by + bh - int(3 * s),
                                   fill=COLORS["bad"], outline="")
            label = bat + ("   \u2022  In use" if active else "")
            c.create_text(bx + bw + int(16 * s), by + bh // 2, anchor="w", text=label,
                          fill=COLORS["ok"] if active else COLORS["dim"], font=f(17))

    def draw_grid(self, c, w, h, s, f, P):
        x0, x1 = P + int(70 * s), w - int(70 * s)
        title = "Save State" if self.view == "save" else "Load State"
        c.create_text(x0, int(158 * s), anchor="nw", text=title, fill=COLORS["text"], font=f(40, "bold"))
        c.create_text(x0, int(216 * s), anchor="nw", text=self.info.get("name", ""), fill=COLORS["dim"],
                      font=f(20), width=x1 - x0)
        cols = self.GRID_COLS
        top, gap = int(270 * s), int(26 * s)
        cw = (x1 - x0 - gap * (cols - 1)) // cols
        pad = int(10 * s)
        img_w = cw - 2 * pad
        img_h = img_w * 9 // 16
        ch = img_h + pad + int(66 * s)
        avail = h - int(150 * s) - top
        rows = max(1, (avail + gap) // (ch + gap))
        sel_row = self.grid_sel // cols
        if sel_row < self.grid_top:
            self.grid_top = sel_row
        elif sel_row >= self.grid_top + rows:
            self.grid_top = sel_row - rows + 1
        first = self.grid_top * cols
        free = next_free_slot([k for k in self.cards if not k.get("new")])
        for n, card in enumerate(self.cards[first:first + rows * cols]):
            i = first + n
            x = x0 + (n % cols) * (cw + gap)
            y = top + (n // cols) * (ch + gap)
            sel = i == self.grid_sel
            round_rect(c, x, y, x + cw, y + ch, int(18 * s), fill=COLORS["panel"],
                       outline=COLORS["accent"] if sel else COLORS["panel"], width=max(2, int(4 * s)))
            ix, iy = x + pad, y + pad
            if card.get("new"):
                round_rect(c, ix, iy, ix + img_w, iy + img_h, int(12 * s), fill=COLORS["panel2"], outline="")
                c.create_text(ix + img_w // 2, iy + img_h // 2, text="+", fill=COLORS["text"], font=f(72, "bold"))
                label, sub = "New save", f"Slot {free}"
            else:
                img = self.thumb(card["thumb"], card["mtime"], img_w, img_h, int(12 * s)) if card["thumb"] else None
                if img:
                    c.create_image(ix, iy, anchor="nw", image=img)
                else:
                    round_rect(c, ix, iy, ix + img_w, iy + img_h, int(12 * s), fill=COLORS["panel2"], outline="")
                    c.create_text(ix + img_w // 2, iy + img_h // 2, text="No picture", fill=COLORS["dim"], font=f(20))
                label, sub = f"Slot {card['slot']}", format_when(card["mtime"])
            ly = iy + img_h + int(33 * s)
            c.create_text(ix + int(6 * s), ly, anchor="w", text=label, fill=COLORS["text"], font=f(22, "bold" if sel else "normal"))
            c.create_text(ix + img_w - int(6 * s), ly, anchor="e", text=sub, fill=COLORS["dim"], font=f(18))
        if len(self.cards) > first + rows * cols:
            c.create_text(x1, int(216 * s), anchor="ne", text="More below \u25bc", fill=COLORS["dim"], font=f(18))

    def draw_aspect(self, c, w, h, s, f, P):
        x0 = P + int(70 * s)
        c.create_text(x0, int(158 * s), anchor="nw", text=self.list_title, fill=COLORS["text"], font=f(40, "bold"))
        c.create_text(x0, int(216 * s), anchor="nw", text=self.info.get("name", ""), fill=COLORS["dim"],
                      font=f(20), width=w - x0 - int(70 * s))
        n = max(1, len(self.aspect_choices))
        row = min(int(76 * s), max(int(52 * s), (h - int(400 * s)) // n))
        y, width = int(280 * s), int(640 * s)
        fit = max(1, (h - int(400 * s)) // row)              # long lists scroll with the selection
        top = max(0, min(self.list_sel - fit // 2, n - fit)) if n > fit else 0
        if top > 0:
            c.create_text(x0 + width // 2, y - int(14 * s), text="\u25b2", fill=COLORS["dim"], font=f(16))
        if top + fit < n:
            c.create_text(x0 + width // 2, y + fit * row + int(2 * s), text="\u25bc", fill=COLORS["dim"], font=f(16))
        for i, (key, label, _) in list(enumerate(self.aspect_choices))[top:top + fit]:
            sel = i == self.list_sel
            mid = y + (row - int(12 * s)) // 2
            round_rect(c, x0, y, x0 + width, y + row - int(12 * s), int(20 * s),
                       fill=COLORS["text"] if sel else COLORS["panel"], outline="")
            fg = COLORS["ink"] if sel else COLORS["text"]
            c.create_text(x0 + int(26 * s), mid, anchor="w", text=label, fill=fg, font=f(26, "bold" if sel else "normal"))
            if key == self.aspect_current:
                c.create_text(x0 + width - int(26 * s), mid, anchor="e", text="\u2713 Current",
                              fill=COLORS["ink"] if sel else COLORS["ok"], font=f(20, "bold"))
            y += row

    def badge(self, c, x, y, s, f, letter, color, text):
        r = int(19 * s)
        c.create_oval(x, y - r, x + 2 * r, y + r, fill=color, outline="")
        c.create_text(x + r, y, text=letter, fill="#ffffff", font=f(15, "bold"))
        t = c.create_text(x + 2 * r + int(12 * s), y, anchor="w", text=text, fill=COLORS["text"], font=f(19))
        return c.bbox(t)[2] + int(40 * s)

    def draw_footer(self, c, w, h, s, f, m):
        if self.status:
            st = c.create_text(m + int(20 * s), h - int(128 * s), anchor="w", text=self.status,
                               fill=self.status_color, font=f(22, "bold"))
            b = c.bbox(st)
            pill = round_rect(c, m, b[1] - int(12 * s), b[2] + int(20 * s), b[3] + int(12 * s), int(22 * s),
                              fill=COLORS["panel"], outline="")
            c.tag_lower(pill, st)
        y = h - int(56 * s)
        x = m
        if self.view == "main":
            x = self.badge(c, x, y, s, f, "A", "#16a34a", "Select")
            x = self.badge(c, x, y, s, f, "B", "#dc2626", "Resume")
            if ITEMS[self.sel][0] == "volume":
                c.create_text(x, y, anchor="w", text="\u25c0 \u25b6  Volume", fill=COLORS["text"], font=f(19))
        elif self.view == "aspect":
            x = self.badge(c, x, y, s, f, "A", "#16a34a", "Apply")
            x = self.badge(c, x, y, s, f, "B", "#dc2626", "Back")
            c.create_text(x, y, anchor="w", text="Start  Resume game", fill=COLORS["text"], font=f(19))
        else:
            x = self.badge(c, x, y, s, f, "A", "#16a34a", "Choose")
            x = self.badge(c, x, y, s, f, "B", "#dc2626", "Back")
            c.create_text(x, y, anchor="w", text="Start  Resume game", fill=COLORS["text"], font=f(19))

def setup_logging():
    handler = logging.handlers.RotatingFileHandler(BASE_DIR / f"{APP_NAME}.log", maxBytes=512_000,
                                                   backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    sys.excepthook = lambda *a: log.critical("Unhandled error", exc_info=a)


def main() -> int:
    if "--restore-settings" in sys.argv:          # game-start hook: quick, silent, never fails the launch
        try:
            if IS_WINDOWS:
                try:
                    ensure_listener()
                except OSError as exc:
                    with open(BASE_DIR / "restore_settings.log", "a", encoding="utf-8") as fh:
                        fh.write(f"Could not start the pause menu: {exc}\n")
            root = str(BASE_DIR.parent)
            n = restore_settings(str(BASE_DIR / "es_overrides.json"), es_file(root, "es_settings.cfg"))
            with open(BASE_DIR / "restore_settings.log", "a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} game start: put back {n} setting(s)\n")
        except Exception as exc:
            try:
                with open(BASE_DIR / "restore_settings.log", "a", encoding="utf-8") as fh:
                    fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} game start: failed: {exc}\n")
            except OSError:
                pass
        return 0
    setup_logging()
    if not IS_WINDOWS:
        print("RetroPauseMenu only runs on Windows.")
        return 1
    mutex = acquire_single_instance()
    if mutex is None:
        log.info("Already running, exiting.")
        return 0
    set_dpi_aware()
    cfg = load_config(BASE_DIR / "config.json")
    try:
        combo_mask(cfg["open_buttons"])
    except ValueError as exc:
        log.error("%s - using default (BACK)", exc)
        cfg["open_buttons"] = ["BACK"]
    app = PauseMenuApp(cfg)
    try:                                   # PCSX2 save/load needs its remote control (read at game start)
        pcsx2 = os.path.join(app.guess_root(), "emulators", "pcsx2")
        if ensure_pcsx2_pine(pcsx2):
            log.info("Switched on PCSX2 remote control (PINE) in %s", pcsx2)
    except Exception as exc:
        log.info("could not switch on PCSX2 remote control: %s", exc)
    app.root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
