"""Which programs are using the microphone right now?

``holders()`` answers a list of ``MicUser`` (src/call_watch.py): process id,
bundle identifier (Mac) and name. It reads names and ids only: no sound is
opened, nothing is recorded, and no permission is asked for.

Mac (macOS 14.2 and later): Core Audio keeps an object for every process that
uses audio, and says of each whether it is taking input right now
(``kAudioProcessPropertyIsRunningInput``), its process id and its bundle
identifier. Read with ctypes from the CoreAudio framework, so nothing new is
installed. An older macOS has no such list and the answer is always empty.

Windows (10 and 11), two readings, put together:
  * the audio system's own sessions (src/win_audio_sessions.py): every
    program with a running microphone stream, by process id and program
    name. This is the direct answer, and it works for the new Teams
    (ms-teams.exe, or the web view inside it, named by Teams).
  * the privacy page's record, under ``CapabilityAccessManager\\ConsentStore\\
    microphone`` in the user's registry (and the machine's, for programs
    started as another user): an app whose last start has no stop yet
    (``LastUsedTimeStop`` is 0) is using it now. Desktop programs are listed
    under ``NonPackaged`` by their path, with ``#`` for each backslash; Store
    apps (the new Teams, WhatsApp) by their package name. Read with winreg.
    Before 4.0.3 this was the only reading, and a Windows 11 PC never offered
    to record a Teams call: the record is the privacy page's, not the audio
    system's, and is not certain to be kept up to date.

Any failure answers an empty list. The backends are classes so the tests can
give fakes: no test reads a real device or the real registry.
"""

from __future__ import annotations

import os
import sys

try:
    from call_watch import MicUser
except ImportError:  # imported as src.mic_users
    from src.call_watch import MicUser


def _fourcc(code: str) -> int:
    return int.from_bytes(code.encode("ascii"), "big")


PROCESS_LIST = _fourcc("prs#")      # kAudioHardwarePropertyProcessObjectList
PROCESS_PID = _fourcc("ppid")       # kAudioProcessPropertyPID
PROCESS_BUNDLE = _fourcc("pbid")    # kAudioProcessPropertyBundleID
PROCESS_INPUT = _fourcc("piri")     # kAudioProcessPropertyIsRunningInput
PROCESS_OUTPUT = _fourcc("piro")    # kAudioProcessPropertyIsRunningOutput
SCOPE_GLOBAL = _fourcc("glob")
SYSTEM_OBJECT = 1


class MacAudio:
    """The few Core Audio calls, made with ctypes. Loaded on first use."""

    def __init__(self):
        import ctypes
        import ctypes.util
        self._c = ctypes
        self._ca = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        self._cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self._proc = ctypes.CDLL("/usr/lib/libproc.dylib")

        class Address(ctypes.Structure):
            _fields_ = [("selector", ctypes.c_uint32), ("scope", ctypes.c_uint32),
                        ("element", ctypes.c_uint32)]
        self._Address = Address
        u32p = ctypes.POINTER(ctypes.c_uint32)
        self._ca.AudioObjectGetPropertyDataSize.argtypes = [
            ctypes.c_uint32, ctypes.POINTER(Address), ctypes.c_uint32, ctypes.c_void_p, u32p]
        self._ca.AudioObjectGetPropertyDataSize.restype = ctypes.c_int32
        self._ca.AudioObjectGetPropertyData.argtypes = [
            ctypes.c_uint32, ctypes.POINTER(Address), ctypes.c_uint32, ctypes.c_void_p, u32p, ctypes.c_void_p]
        self._ca.AudioObjectGetPropertyData.restype = ctypes.c_int32
        self._cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        self._cf.CFStringGetCString.restype = ctypes.c_bool
        self._cf.CFRelease.argtypes = [ctypes.c_void_p]
        self._proc.proc_name.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self._proc.proc_name.restype = ctypes.c_int

    def _get(self, obj: int, selector: int, ctype):
        c = self._c
        addr = self._Address(selector, SCOPE_GLOBAL, 0)
        value = ctype()
        size = c.c_uint32(c.sizeof(value))
        if self._ca.AudioObjectGetPropertyData(obj, c.byref(addr), 0, None, c.byref(size), c.byref(value)):
            return None
        return value.value

    def processes(self) -> list:
        c = self._c
        addr = self._Address(PROCESS_LIST, SCOPE_GLOBAL, 0)
        size = c.c_uint32(0)
        if self._ca.AudioObjectGetPropertyDataSize(SYSTEM_OBJECT, c.byref(addr), 0, None, c.byref(size)):
            return []
        count = size.value // 4
        if count <= 0:
            return []
        ids = (c.c_uint32 * count)()
        if self._ca.AudioObjectGetPropertyData(SYSTEM_OBJECT, c.byref(addr), 0, None, c.byref(size), ids):
            return []
        return list(ids[: size.value // 4])

    def taking_input(self, obj: int) -> bool:
        return bool(self._get(obj, PROCESS_INPUT, self._c.c_uint32))

    def giving_output(self, obj: int) -> bool:
        return bool(self._get(obj, PROCESS_OUTPUT, self._c.c_uint32))

    def pid(self, obj: int) -> int:
        return int(self._get(obj, PROCESS_PID, self._c.c_int32) or 0)

    def bundle_id(self, obj: int) -> str:
        ref = self._get(obj, PROCESS_BUNDLE, self._c.c_void_p)
        if not ref:
            return ""
        try:
            buf = self._c.create_string_buffer(512)
            ok = self._cf.CFStringGetCString(ref, buf, 512, 0x08000100)   # UTF-8
            return buf.value.decode("utf-8", "replace") if ok else ""
        finally:
            self._cf.CFRelease(ref)

    def name(self, pid: int) -> str:
        buf = self._c.create_string_buffer(256)
        n = self._proc.proc_name(pid, buf, 256)
        return buf.value.decode("utf-8", "replace") if n > 0 else ""


def mac_holders(audio=None) -> list:
    try:
        audio = audio or MacAudio()
        out = []
        for obj in audio.processes():
            if not audio.taking_input(obj):
                continue
            pid = audio.pid(obj)
            out.append(MicUser(pid=pid, bundle_id=audio.bundle_id(obj), name=audio.name(pid) if pid else ""))
        return out
    except Exception:
        return []


CONSENT_KEY = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"


class WinRegistry:
    """Reads under HKEY_CURRENT_USER (or ``hive``) with winreg.
    ``subkeys(path)`` and ``value(path, name)``."""

    def __init__(self, hive=None):
        import winreg
        self._w = winreg
        self._hive = hive if hive is not None else winreg.HKEY_CURRENT_USER

    def subkeys(self, path: str) -> list:
        w = self._w
        try:
            with w.OpenKey(self._hive, path) as key:
                out, i = [], 0
                while True:
                    try:
                        out.append(w.EnumKey(key, i))
                    except OSError:
                        return out
                    i += 1
        except OSError:
            return []

    def value(self, path: str, name: str):
        w = self._w
        try:
            with w.OpenKey(self._hive, path) as key:
                return w.QueryValueEx(key, name)[0]
        except OSError:
            return None


def _in_use(reg, path: str) -> bool:
    """Started and not stopped: a stop of 0, or none written yet."""
    start, stop = reg.value(path, "LastUsedTimeStart"), reg.value(path, "LastUsedTimeStop")
    return isinstance(start, int) and start > 0 and (stop == 0 or stop is None)


def _program_name(entry: str) -> str:
    """"C:#Program Files#Zoom#bin#Zoom.exe" -> "Zoom"; a package name
    "MSTeams_8wekyb3d8bbwe" -> "MSTeams"."""
    last = entry.replace("/", "#").replace("\\", "#").split("#")[-1]
    if last.lower().endswith(".exe"):
        return last[:-4]
    return last.split("_")[0]


_STORE_NAMES = {"msteams": "Teams", "microsoftteams": "Teams", "5319275a.whatsappdesktop": "WhatsApp",
                "microsoft.skypeapp": "Skype", "zoom.zoomrooms": "Zoom",
                "microsoft.copilot": "Copilot", "microsoft.microsoftofficehub": "Copilot",
                "openai.chatgpt-desktop": "ChatGPT", "anthropic.claude": "Claude"}


def registry_holders(reg=None) -> list:
    """The privacy page's record, as MicUser with no process id."""
    try:
        reg = reg or WinRegistry()
        out = []
        for entry in reg.subkeys(CONSENT_KEY):
            if entry == "NonPackaged":
                continue
            if _in_use(reg, CONSENT_KEY + "\\" + entry):
                name = _program_name(entry)
                out.append(MicUser(pid=0, name=_STORE_NAMES.get(name.lower(), name)))
        nonpackaged = CONSENT_KEY + "\\NonPackaged"
        for entry in reg.subkeys(nonpackaged):
            if _in_use(reg, nonpackaged + "\\" + entry):
                out.append(MicUser(pid=0, name=_program_name(entry)))
        return out
    except Exception:
        return []


def windows_mic_blocked(reg=None, machine_reg=None) -> bool:
    """A switch on Windows' microphone page keeps desktop apps from it: the
    whole computer's ("Microphone access"), this person's, or the one for
    desktop apps. For explaining a recording that came back silent, never for
    refusing one: some programs are heard whatever these say. Never raises."""
    desktop = CONSENT_KEY + "\\NonPackaged"
    try:
        for where in (reg or WinRegistry(), machine_reg or _machine_registry()):
            for path in (CONSENT_KEY, desktop):
                if str(where.value(path, "Value") or "").strip().lower() == "deny":
                    return True
    except Exception:       # noqa: BLE001 - not Windows, or not readable: nothing is known
        pass
    return False


def _machine_registry():
    import winreg
    return WinRegistry(winreg.HKEY_LOCAL_MACHINE)


def windows_holders(reg=None, audio=None, machine_reg=None) -> list:
    """The audio system's capture sessions first (with process ids and the
    program's description), then whatever only the registry records, one
    entry a program. Never raises."""
    try:
        import win_audio_sessions as _was
    except ImportError:  # imported as src.mic_users
        from src import win_audio_sessions as _was
    out, names = [], set()
    if audio is not False:
        for app in _was.capturing(audio):
            out.append(MicUser(pid=app.pid, name=app.name, display=app.display))
            names.add(app.name.lower())
    regs = [reg] if reg is not None else [None]
    if machine_reg is not None:
        regs.append(machine_reg)
    elif reg is None:
        try:
            regs.append(_machine_registry())
        except Exception:  # noqa: BLE001
            pass
    for r in regs:
        for user in registry_holders(r):
            if user.name.lower() not in names:
                out.append(user)
                names.add(user.name.lower())
    return out


def holders() -> list:
    if sys.platform == "darwin":
        return mac_holders()
    if sys.platform == "win32":
        return windows_holders()
    return []


# ── Which programs are playing sound (for voice chats with an AI) ───────────
# Mac: the same Core Audio process objects, ``kAudioProcessPropertyIsRunningOutput``
# (an output stream is running). Windows: the speakers' audio sessions whose
# meter is above PLAYING_PEAK right now (src/win_audio_sessions.py playing).
# Names and ids only; nothing is heard.

PLAYING_PEAK = 0.01                 # about -40 dBFS: an output that is really sounding


def mac_players(audio=None) -> list:
    try:
        audio = audio or MacAudio()
        out = []
        for obj in audio.processes():
            if not audio.giving_output(obj):
                continue
            pid = audio.pid(obj)
            out.append(MicUser(pid=pid, bundle_id=audio.bundle_id(obj), name=audio.name(pid) if pid else ""))
        return out
    except Exception:
        return []


def windows_players(audio=None) -> list:
    try:
        import win_audio_sessions as _was
    except ImportError:  # imported as src.mic_users
        from src import win_audio_sessions as _was
    return [MicUser(pid=a.pid, name=a.name, display=a.display)
            for a in _was.playing(audio, min_peak=PLAYING_PEAK)]


def players() -> list:
    if sys.platform == "darwin":
        return mac_players()
    if sys.platform == "win32":
        return windows_players()
    return []


def own_pids() -> set:
    """Waffler's own process. Its helpers (the meeting microphone, the
    overlay) carry Waffler's name or bundle id and are told apart by that
    (src/call_watch.py OWN_NAMES, OWN_BUNDLES)."""
    return {os.getpid()}
