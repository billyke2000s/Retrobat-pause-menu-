"""Read non-XInput controllers through RetroBat's SDL2 and saved ES mappings."""
import ctypes as ct
import logging
import xml.etree.ElementTree as ET


class Guid(ct.Structure):
    _fields_ = [("data", ct.c_ubyte * 16)]


NAMES = {
    "select": "BACK", "start": "START", "a": "A", "b": "B", "x": "X", "y": "Y",
    "up": "DPAD_UP", "down": "DPAD_DOWN", "left": "DPAD_LEFT", "right": "DPAD_RIGHT",
    "pageup": "LEFT_SHOULDER", "pagedown": "RIGHT_SHOULDER",
    "l3": "LEFT_THUMB", "r3": "RIGHT_THUMB",
}
LOG = logging.getLogger("RetroPauseMenu")


def bindings(profile, masks):
    result = []
    for entry in profile.findall("input"):
        name, kind = entry.get("name"), entry.get("type")
        if kind not in ("hat", "axis", "button"):
            continue
        try:
            index, direction = int(entry.get("id")), int(entry.get("value"))
        except (ValueError, TypeError):
            continue
        if index < 0:
            continue
        if name in NAMES:
            result.append((kind, index, direction, masks[NAMES[name]]))
        if kind == "axis" and name in ("joystick1left", "joystick1up"):
            pair = ("DPAD_LEFT", "DPAD_RIGHT") if name == "joystick1left" else ("DPAD_UP", "DPAD_DOWN")
            result.extend([(kind, index, direction, masks[pair[0]]), (kind, index, -direction, masks[pair[1]])])
    return result


class RetroBatPads:
    def __init__(self, root, masks):
        self.profiles = ET.parse(root / "emulationstation/.emulationstation/es_input.cfg").findall(
            "./inputConfig[@type='joystick']")
        self.masks = masks
        self.devices = {}
        self.scan_at = 0
        self.dll = ct.CDLL(str(root / "emulationstation/SDL2.dll"))
        signatures = {
            "SetHint": (ct.c_int, ct.c_char_p, ct.c_char_p),
            "InitSubSystem": (ct.c_int, ct.c_uint32), "GetError": (ct.c_char_p,),
            "PumpEvents": (None,), "NumJoysticks": (ct.c_int,), "JoystickUpdate": (None,),
            "JoystickEventState": (ct.c_int, ct.c_int),
            "JoystickGetDeviceInstanceID": (ct.c_int32, ct.c_int),
            "JoystickGetDeviceGUID": (Guid, ct.c_int), "JoystickNameForIndex": (ct.c_char_p, ct.c_int),
            "JoystickPathForIndex": (ct.c_char_p, ct.c_int),
            "JoystickOpen": (ct.c_void_p, ct.c_int), "JoystickClose": (None, ct.c_void_p),
            "JoystickGetAttached": (ct.c_int, ct.c_void_p),
            "JoystickGetButton": (ct.c_uint8, ct.c_void_p, ct.c_int),
            "JoystickGetHat": (ct.c_uint8, ct.c_void_p, ct.c_int),
            "JoystickGetAxis": (ct.c_int16, ct.c_void_p, ct.c_int),
        }
        for name, (result, *params) in signatures.items():
            fn = getattr(self.dll, "SDL_" + name)
            fn.argtypes = params
            fn.restype = result
        self.dll.SDL_SetHint(b"SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", b"1")
        if self.dll.SDL_InitSubSystem(0x200) < 0:
            raise OSError(self.dll.SDL_GetError())
        self.dll.SDL_JoystickEventState(0)  # poll directly, without queuing button events

    def profile(self, guid, name):
        for p in self.profiles:
            if p.get("deviceGUID", "").lower() == guid:
                return p
        for p in self.profiles:
            if p.get("deviceName", "").casefold() == name.casefold():
                return p
        # SDL versions may encode different CRC and driver bytes for the same USB device.
        def usb_id(value):
            return value[8:12], value[16:20]
        key = usb_id(guid)
        same = [p for p in self.profiles if usb_id(p.get("deviceGUID", "")) == key]
        return same[0] if len(same) == 1 and all(k and k != "0000" for k in key) else None

    def scan(self):
        s = self.dll
        s.SDL_PumpEvents()
        for i in range(s.SDL_NumJoysticks()):
            inst = s.SDL_JoystickGetDeviceInstanceID(i)
            if inst < 0 or inst in self.devices:
                continue
            guid = bytes(s.SDL_JoystickGetDeviceGUID(i).data).hex()
            name = (s.SDL_JoystickNameForIndex(i) or b"").decode("utf-8", "replace")
            path = (s.SDL_JoystickPathForIndex(i) or b"").lower()
            # SDL labels its XInput backend with 'x' in byte 14. Native XInput
            # already provides these slots, including their battery readings.
            if guid[28:30] == "78" or b"&ig_" in path or path.startswith(b"xinput"):
                continue
            p = self.profile(guid, name)
            if p is None:
                continue
            mapping = bindings(p, self.masks)
            if not any(mask == self.masks["BACK"] for _, _, _, mask in mapping):
                continue
            handle = s.SDL_JoystickOpen(i)
            if handle:
                self.devices[inst] = (handle, mapping)
                LOG.info("RetroBat controller: %s (%s), mapping %s", name, guid, p.get("deviceName"))

    def poll(self, now):
        if now >= self.scan_at:
            self.scan_at = now + 1
            self.scan()
        s = self.dll
        s.SDL_JoystickUpdate()
        pads = {}
        for inst, (handle, mapping) in list(self.devices.items()):
            if not s.SDL_JoystickGetAttached(handle):
                s.SDL_JoystickClose(handle)
                del self.devices[inst]
                continue
            buttons = 0
            for kind, index, direction, mask in mapping:
                if kind == "button":
                    down = s.SDL_JoystickGetButton(handle, index)
                elif kind == "hat":
                    down = s.SDL_JoystickGetHat(handle, index) & direction
                else:
                    down = s.SDL_JoystickGetAxis(handle, index) * direction > 16000
                if down:
                    buttons |= mask
            pads[4 + inst] = buttons
        return pads
