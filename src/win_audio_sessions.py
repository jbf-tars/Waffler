"""Which programs are using the microphone, or playing sound, on Windows, read
from the audio system itself.

Windows keeps an "audio session" for every program that opens a sound stream,
on each microphone (capture) and each speaker (render) device. Core Audio's
session manager (``IAudioSessionManager2``) lists them, with the process id
behind each, whether it is active (the stream is running) and, for sound
going out, its peak meter (how loud it is right now). That is the direct
answer to "who has the microphone now": the registry's consent store
(src/mic_users.py) is only a record the privacy page keeps, without process
ids, and it is not certain every Windows 11 version keeps it up to date.

Only names and numbers are read. No sound is opened and nothing is recorded:
the same calls the Volume Mixer makes. Read with ctypes from ole32, kernel32
and version.dll, so nothing new is installed (as src/quiet_mic.py does).

A process is named by its program file ("ms-teams", "chrome", "claude") and,
for showing, by the program's own description ("Microsoft Teams", "Claude").
A web view's helper (``msedgewebview2.exe``, which runs inside the new Teams,
the Copilot app, WhatsApp and others) is named by the program that started
it, so it is that app and not "Edge" that is said to use the microphone.

Any failure answers an empty list. The backend is a class so tests give a
fake: no test reads a real device.
"""

from __future__ import annotations

import sys
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

CAPTURE, RENDER = 1, 0                  # EDataFlow: eCapture, eRender
SESSION_ACTIVE = 1                      # AudioSessionStateActive
# A web view's process and other hosts are named by the app that started them.
HOSTS = ("msedgewebview2", "webview2", "applicationframehost", "runtimebroker")
MAX_HOST_HOPS = 4


class Session(NamedTuple):
    pid: int
    active: bool
    peak: float = 0.0                   # 0..1, render sessions only
    system: bool = False                # the "System sounds" session


class Proc(NamedTuple):
    exe: str                            # "ms-teams.exe"
    parent: int


class AppIdentity(NamedTuple):
    pid: int                            # the app's process (after the host hops)
    name: str                           # the program file's name, no ".exe", as written
    display: str                        # the program's description, or ""


def exe_base(exe: str) -> str:
    n = (exe or "").strip().split("\\")[-1].split("/")[-1]
    return n[:-4] if n.lower().endswith(".exe") else n


def resolve(pid: int, procs: Dict[int, Proc]) -> Tuple[int, str]:
    """(pid, name) of the app behind ``pid``: a web view's process is named by
    the program that started it, up to MAX_HOST_HOPS steps up."""
    seen = set()
    cur = pid
    name = exe_base(procs[pid].exe) if pid in procs else ""
    for _ in range(MAX_HOST_HOPS):
        if cur not in procs or cur in seen or name.lower() not in HOSTS:
            break
        seen.add(cur)
        parent = procs[cur].parent
        if parent not in procs or parent == cur:
            break
        cur, name = parent, exe_base(procs[parent].exe)
    return cur, name


class Reader:
    """What the module needs from Windows. ``sessions(flow)``, ``processes()``
    ({pid: Proc}), ``image_path(pid)`` and ``description(path)``; the real one
    is WinAudio below."""

    def sessions(self, flow: int) -> List[Session]:
        raise NotImplementedError

    def processes(self) -> Dict[int, Proc]:
        raise NotImplementedError

    def image_path(self, pid: int) -> str:
        return ""

    def description(self, path: str) -> str:
        return ""


_DESCRIPTIONS: Dict[str, str] = {}


def _identity(reader: Reader, pid: int, procs: Dict[int, Proc]) -> Optional[AppIdentity]:
    if pid <= 0 or pid not in procs:
        return None
    app_pid, name = resolve(pid, procs)
    display = ""
    try:
        path = reader.image_path(app_pid)
        if path:
            if path not in _DESCRIPTIONS:
                _DESCRIPTIONS[path] = (reader.description(path) or "").strip()
            display = _DESCRIPTIONS[path]
    except Exception:  # noqa: BLE001
        display = ""
    return AppIdentity(app_pid, name, display)


def capturing(reader: Optional[Reader] = None) -> List[AppIdentity]:
    """The apps with a running microphone stream now, one entry an app."""
    return _apps(reader, CAPTURE, lambda s: s.active)


def playing(reader: Optional[Reader] = None, min_peak: float = 0.0) -> List[AppIdentity]:
    """The apps with sound going out now (an active stream whose meter is
    above ``min_peak``), one entry an app. The system sounds are not an app."""
    return _apps(reader, RENDER, lambda s: s.active and not s.system and s.peak > min_peak)


def _apps(reader, flow, keep: Callable[[Session], bool]) -> List[AppIdentity]:
    try:
        reader = reader or WinAudio()
        sessions = [s for s in reader.sessions(flow) if keep(s)]
        if not sessions:
            return []
        procs = reader.processes()
        out, seen = [], set()
        for s in sessions:
            who = _identity(reader, s.pid, procs)
            if who is None or who.pid in seen:
                continue
            seen.add(who.pid)
            out.append(who)
        return out
    except Exception:  # noqa: BLE001
        return []


# ── the real one: Core Audio through ctypes ─────────────────────────────────
# Each COM call is the method at a slot of the object's table, taking the
# object first and returning an HRESULT (negative on failure). Slots 0..2 are
# IUnknown's: QueryInterface, AddRef, Release.

_CLSID_MMDEVICE_ENUMERATOR = "BCDE0395-E52F-467C-8E3D-C4579291692E"
_IID_IMMDEVICE_ENUMERATOR = "A95664D2-9614-4F35-A746-DE8DB63617E6"
_IID_IAUDIO_SESSION_MANAGER2 = "77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F"
_IID_IAUDIO_SESSION_CONTROL2 = "BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D"
_IID_IAUDIO_METER_INFORMATION = "C02216F6-8C67-4B5B-9D00-D008E73E0064"
_COINIT_MULTITHREADED = 0
_RPC_E_CHANGED_MODE = -2147417850
_CLSCTX_ALL = 23
_DEVICE_STATE_ACTIVE = 1
_QUERY_INTERFACE, _RELEASE = 0, 2
_ENUM_ENDPOINTS = 3                 # IMMDeviceEnumerator::EnumAudioEndpoints
_COLLECTION_COUNT, _COLLECTION_ITEM = 3, 4
_DEVICE_ACTIVATE = 3                # IMMDevice::Activate
_MANAGER_ENUMERATOR = 5             # IAudioSessionManager2::GetSessionEnumerator
_SESSIONS_COUNT, _SESSIONS_GET = 3, 4
_CONTROL_STATE = 3                  # IAudioSessionControl::GetState
_CONTROL2_PID = 14                  # IAudioSessionControl2::GetProcessId
_CONTROL2_IS_SYSTEM = 15            # IAudioSessionControl2::IsSystemSoundsSession (S_OK = yes)
_METER_PEAK = 3                     # IAudioMeterInformation::GetPeakValue
_TH32CS_SNAPPROCESS = 2
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _guid(text: str):
    import ctypes
    import uuid

    class GUID(ctypes.Structure):
        _fields_ = [("data", ctypes.c_ubyte * 16)]
    return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


class WinAudio(Reader):
    """Core Audio's sessions, the process list and a program's description.
    Raises off Windows (ctypes has no WinDLL there); callers catch."""

    def __init__(self):
        import ctypes
        from ctypes import c_int32, c_uint32, c_void_p
        if not sys.platform.startswith("win"):
            raise OSError("Windows only")
        self._c = ctypes
        ole32 = ctypes.WinDLL("ole32")
        self._init, self._uninit = ole32.CoInitializeEx, ole32.CoUninitialize
        self._init.argtypes, self._init.restype = (c_void_p, c_uint32), c_int32
        self._uninit.argtypes, self._uninit.restype = (), None
        self._create = ole32.CoCreateInstance
        self._create.argtypes = (c_void_p, c_void_p, c_uint32, c_void_p, c_void_p)
        self._create.restype = c_int32
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def _call(self, obj, slot, *args, argtypes=()):
        c = self._c
        vtbl = c.cast(obj, c.POINTER(c.POINTER(c.c_void_p)))[0]
        fn = c.WINFUNCTYPE(c.c_int32, c.c_void_p, *argtypes)(vtbl[slot])
        return fn(obj, *args)

    def _release(self, obj):
        try:
            if obj:
                self._call(obj, _RELEASE)
        except Exception:  # noqa: BLE001
            pass

    def sessions(self, flow: int) -> List[Session]:
        c = self._c
        from ctypes import byref, c_float, c_int, c_uint32, c_void_p
        hr = self._init(None, _COINIT_MULTITHREADED)
        if hr < 0 and hr != _RPC_E_CHANGED_MODE:
            return []
        held: list = []
        out: List[Session] = []
        try:
            enum = c_void_p()
            if self._create(byref(_guid(_CLSID_MMDEVICE_ENUMERATOR)), None, _CLSCTX_ALL,
                            byref(_guid(_IID_IMMDEVICE_ENUMERATOR)), byref(enum)) < 0 or not enum.value:
                return []
            held.append(enum.value)
            coll = c_void_p()
            if self._call(enum.value, _ENUM_ENDPOINTS, flow, _DEVICE_STATE_ACTIVE, byref(coll),
                          argtypes=(c_int, c_uint32, c_void_p)) < 0 or not coll.value:
                return []
            held.append(coll.value)
            count = c_uint32()
            if self._call(coll.value, _COLLECTION_COUNT, byref(count), argtypes=(c_void_p,)) < 0:
                return []
            for i in range(count.value):
                device = c_void_p()
                if self._call(coll.value, _COLLECTION_ITEM, i, byref(device),
                              argtypes=(c_uint32, c_void_p)) < 0 or not device.value:
                    continue
                try:
                    out.extend(self._device_sessions(device.value))
                finally:
                    self._release(device.value)
            return out
        finally:
            for obj in reversed(held):
                self._release(obj)
            if hr >= 0:
                self._uninit()

    def _device_sessions(self, device) -> List[Session]:
        from ctypes import byref, c_float, c_int, c_uint32, c_void_p
        manager = c_void_p()
        if self._call(device, _DEVICE_ACTIVATE, byref(_guid(_IID_IAUDIO_SESSION_MANAGER2)), _CLSCTX_ALL,
                      None, byref(manager), argtypes=(c_void_p, c_uint32, c_void_p, c_void_p)) < 0 \
                or not manager.value:
            return []
        out = []
        sessions = c_void_p()
        try:
            if self._call(manager.value, _MANAGER_ENUMERATOR, byref(sessions), argtypes=(c_void_p,)) < 0 \
                    or not sessions.value:
                return []
            n = c_int()
            if self._call(sessions.value, _SESSIONS_COUNT, byref(n), argtypes=(c_void_p,)) < 0:
                return []
            for i in range(n.value):
                control = c_void_p()
                if self._call(sessions.value, _SESSIONS_GET, i, byref(control),
                              argtypes=(c_int, c_void_p)) < 0 or not control.value:
                    continue
                try:
                    s = self._session(control.value)
                    if s is not None:
                        out.append(s)
                finally:
                    self._release(control.value)
            return out
        finally:
            self._release(sessions.value)
            self._release(manager.value)

    def _session(self, control) -> Optional[Session]:
        from ctypes import byref, c_float, c_int, c_uint32, c_void_p
        state = c_int()
        if self._call(control, _CONTROL_STATE, byref(state), argtypes=(c_void_p,)) < 0:
            return None
        control2 = c_void_p()
        if self._call(control, _QUERY_INTERFACE, byref(_guid(_IID_IAUDIO_SESSION_CONTROL2)), byref(control2),
                      argtypes=(c_void_p, c_void_p)) < 0 or not control2.value:
            return None
        pid = c_uint32()
        system = False
        try:
            if self._call(control2.value, _CONTROL2_PID, byref(pid), argtypes=(c_void_p,)) < 0:
                pid.value = 0
            system = self._call(control2.value, _CONTROL2_IS_SYSTEM) == 0
        finally:
            self._release(control2.value)
        peak = 0.0
        meter = c_void_p()
        if self._call(control, _QUERY_INTERFACE, byref(_guid(_IID_IAUDIO_METER_INFORMATION)), byref(meter),
                      argtypes=(c_void_p, c_void_p)) >= 0 and meter.value:
            try:
                value = c_float()
                if self._call(meter.value, _METER_PEAK, byref(value), argtypes=(c_void_p,)) >= 0:
                    peak = float(value.value)
            finally:
                self._release(meter.value)
        return Session(int(pid.value), state.value == SESSION_ACTIVE, peak, system)

    def processes(self) -> Dict[int, Proc]:
        c = self._c
        from ctypes import wintypes as wt

        class PROCESSENTRY32W(c.Structure):
            _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                        ("th32DefaultHeapID", c.c_size_t), ("th32ModuleID", wt.DWORD),
                        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                        ("pcPriClassBase", c.c_long), ("dwFlags", wt.DWORD),
                        ("szExeFile", c.c_wchar * 260)]
        k = self._k32
        k.CreateToolhelp32Snapshot.argtypes, k.CreateToolhelp32Snapshot.restype = (wt.DWORD, wt.DWORD), wt.HANDLE
        k.Process32FirstW.argtypes = (wt.HANDLE, c.POINTER(PROCESSENTRY32W))
        k.Process32NextW.argtypes = (wt.HANDLE, c.POINTER(PROCESSENTRY32W))
        k.Process32FirstW.restype = k.Process32NextW.restype = wt.BOOL
        k.CloseHandle.argtypes, k.CloseHandle.restype = (wt.HANDLE,), wt.BOOL
        snap = k.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snap or snap == wt.HANDLE(-1).value:
            return {}
        out: Dict[int, Proc] = {}
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = c.sizeof(PROCESSENTRY32W)
            ok = k.Process32FirstW(snap, c.byref(entry))
            while ok:
                out[int(entry.th32ProcessID)] = Proc(entry.szExeFile, int(entry.th32ParentProcessID))
                ok = k.Process32NextW(snap, c.byref(entry))
        finally:
            k.CloseHandle(snap)
        return out

    def image_path(self, pid: int) -> str:
        c = self._c
        from ctypes import wintypes as wt
        k = self._k32
        k.OpenProcess.argtypes, k.OpenProcess.restype = (wt.DWORD, wt.BOOL, wt.DWORD), wt.HANDLE
        k.QueryFullProcessImageNameW.argtypes = (wt.HANDLE, wt.DWORD, wt.LPWSTR, c.POINTER(wt.DWORD))
        k.QueryFullProcessImageNameW.restype = wt.BOOL
        h = k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return ""
        try:
            buf = c.create_unicode_buffer(1024)
            size = wt.DWORD(1024)
            return buf.value if k.QueryFullProcessImageNameW(h, 0, buf, c.byref(size)) else ""
        finally:
            k.CloseHandle(h)

    def description(self, path: str) -> str:
        """The program's own FileDescription ("Microsoft Teams"), or ""."""
        c = self._c
        from ctypes import wintypes as wt
        v = c.WinDLL("version")
        v.GetFileVersionInfoSizeW.argtypes, v.GetFileVersionInfoSizeW.restype = (wt.LPCWSTR, c.c_void_p), wt.DWORD
        v.GetFileVersionInfoW.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, c.c_void_p)
        v.GetFileVersionInfoW.restype = wt.BOOL
        v.VerQueryValueW.argtypes = (c.c_void_p, wt.LPCWSTR, c.POINTER(c.c_void_p), c.POINTER(wt.UINT))
        v.VerQueryValueW.restype = wt.BOOL
        size = v.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        data = c.create_string_buffer(size)
        if not v.GetFileVersionInfoW(path, 0, size, data):
            return ""
        ptr, length = c.c_void_p(), wt.UINT()
        langs = []
        if v.VerQueryValueW(data, "\\VarFileInfo\\Translation", c.byref(ptr), c.byref(length)) and ptr.value:
            pairs = c.cast(ptr, c.POINTER(c.c_uint16 * 2))
            for i in range(length.value // 4):
                lang, cp = pairs[i][0], pairs[i][1]
                langs.append(f"{lang:04x}{cp:04x}")
        for code in langs + ["040904b0", "040904e4"]:
            if v.VerQueryValueW(data, f"\\StringFileInfo\\{code}\\FileDescription", c.byref(ptr),
                                c.byref(length)) and ptr.value and length.value:
                return c.wstring_at(ptr.value, max(0, length.value - 1)).strip("\x00 ")
        return ""
