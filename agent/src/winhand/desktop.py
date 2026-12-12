"""The visible desktop: screenshots, windows, mouse and keyboard, clipboard (Windows).

Everything works in physical pixels (the process is made per-monitor DPI aware), so a
screenshot, a window rectangle and a click all use the same coordinates. Input defaults to
the coordinate space of the latest screenshot, which may have been scaled down to fit a
vision model: the conversion back to the screen happens here, not in the model's head.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import re
import sys
import threading
import time
import uuid
from ctypes import wintypes

from . import media

IS_WINDOWS = sys.platform == "win32"


class DesktopError(RuntimeError):
    pass


DESKTOP_MESSAGES = {
    "locked": "The screen is locked: Windows lets no program see or operate the desktop until the person "
    "signs in at the machine. Commands, files and sessions keep working; ask them to unlock it.",
    "secure": "Windows is showing a secure screen (a UAC prompt, the Ctrl+Alt+Del screen or the lock "
    "screen): no program can see or operate it, only the person at the machine can answer it. Commands, "
    "files and sessions keep working.",
    "disconnected": "This Windows session is disconnected (Remote Desktop was closed without signing "
    "out): it has no screen until someone reconnects or signs in at the machine. Commands, files and "
    "sessions keep working.",
}


class OwnerBusy(DesktopError):
    """The person at the machine is using the mouse or keyboard (presence.py)."""


class BackgroundUnavailable(DesktopError):
    """The action has no way that leaves the foreground and the real mouse alone; nothing was done."""


class OwnerStopped(DesktopError):
    """The person pressed the stop keys (presence.py)."""


class DesktopUnavailable(DesktopError):
    """The desktop cannot be seen or operated right now (locked, a secure screen, disconnected)."""

    def __init__(self, state: str):
        self.state = state
        super().__init__(DESKTOP_MESSAGES[state])


def _require_windows() -> None:
    if not IS_WINDOWS:
        raise DesktopError("desktop tools are only available on Windows")


_dpi_done = False


def _dpi_aware() -> None:
    global _dpi_done
    if _dpi_done or not IS_WINDOWS:
        return
    _dpi_done = True
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi")

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.UINT),
            ("flags", wintypes.UINT),
            ("showCmd", wintypes.UINT),
            ("ptMinPosition", wintypes.POINT),
            ("ptMaxPosition", wintypes.POINT),
            ("rcNormalPosition", RECT),
        ]

    class GUITHREADINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hwndActive", wintypes.HWND),
            ("hwndFocus", wintypes.HWND),
            ("hwndCapture", wintypes.HWND),
            ("hwndMenuOwner", wintypes.HWND),
            ("hwndMoveSize", wintypes.HWND),
            ("hwndCaret", wintypes.HWND),
            ("rcCaret", RECT),
        ]

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", RECT),
            ("rcWork", RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(RECT), wintypes.LPARAM
    )
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.EnableWindow.restype = wintypes.BOOL
    user32.GetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
    user32.GetWindowPlacement.restype = wintypes.BOOL
    user32.SetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
    user32.SetWindowPlacement.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p, wintypes.UINT, wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]  # fmt: skip
    user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
    user32.RealGetWindowClassW.argtypes = [wintypes.HWND, wintypes.LPWSTR, wintypes.UINT]
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]  # fmt: skip
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
    user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(RECT),
        MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT
    ]  # fmt: skip
    dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
    ]  # fmt: skip
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    wtsapi32.WTSQuerySessionInformationW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)
    ]  # fmt: skip
    wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
    ]  # fmt: skip
    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = wintypes.HMONITOR
    try:
        user32.GetDpiForSystem.restype = wintypes.UINT
    except AttributeError:  # before Windows 10 1607
        pass
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.GetDpiForMonitor.argtypes = [
            wintypes.HMONITOR, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)
        ]  # fmt: skip
    except (OSError, AttributeError):  # before Windows 8.1
        shcore = None


# ----------------------------------------------------------- desktop state


def _session() -> tuple[int | None, int | None]:
    """(connect state, lock flag) of this process's Windows session; None where unknown."""
    pointer = ctypes.c_void_p()
    size = wintypes.DWORD()
    # WTS_CURRENT_SESSION, WTSSessionInfoEx
    if not wtsapi32.WTSQuerySessionInformationW(
        None, 0xFFFFFFFF, 25, ctypes.byref(pointer), ctypes.byref(size)
    ):
        return None, None
    try:
        if not pointer.value or size.value < 20:
            return None, None
        # WTSINFOEXW: Level, then (8-byte aligned) SessionId, SessionState, SessionFlags
        level, _pad, _session_id, state, flags = (ctypes.c_uint32 * 5).from_address(pointer.value)
        return (state, flags) if level == 1 else (None, None)
    finally:
        wtsapi32.WTSFreeMemory(pointer)


def _input_desktop() -> str | None:
    """The desktop that gets keyboard and mouse input ('Default' normally); '' when this process may
    not open it (the lock screen or a UAC prompt), None when unknown."""
    handle = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
    if not handle:
        return "" if ctypes.get_last_error() == 5 else None  # ERROR_ACCESS_DENIED
    try:
        buffer = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD()
        if not user32.GetUserObjectInformationW(
            handle, 2, buffer, ctypes.sizeof(buffer), ctypes.byref(needed)
        ):
            return None  # UOI_NAME
        return buffer.value
    finally:
        user32.CloseDesktop(handle)


def desktop_state() -> str:
    """'ok', 'locked', 'secure' (a UAC prompt or another secure screen) or 'disconnected'. What cannot
    be read counts as 'ok': a failed check must not stand in the way."""
    if not IS_WINDOWS:
        return "ok"
    try:
        state, flags = _session()
        if state == 4:  # WTSDisconnected
            return "disconnected"
        if flags == 0:  # WTS_SESSIONSTATE_LOCK
            return "locked"
        name = _input_desktop()
    except (OSError, AttributeError):
        return "ok"
    return "ok" if name is None or name.lower() == "default" else "secure"


def require_desktop() -> None:
    state = desktop_state()
    if state != "ok":
        raise DesktopUnavailable(state)


# ------------------------------------------------------- administrator windows

_levels: dict[int, tuple[float, int | None]] = {}


def _read_integrity(pid: int) -> int | None:
    process = kernel32.GetCurrentProcess() if pid == 0 else kernel32.OpenProcess(0x1000, False, pid)
    if not process:  # PROCESS_QUERY_LIMITED_INFORMATION refused
        return None
    try:
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(process, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            return None
        try:
            buffer = ctypes.create_string_buffer(128)
            needed = wintypes.DWORD()
            if not advapi32.GetTokenInformation(token, 25, buffer, 128, ctypes.byref(needed)):
                return None  # TokenIntegrityLevel
            sid = ctypes.c_void_p.from_buffer(buffer).value  # TOKEN_MANDATORY_LABEL.Label.Sid
            count = advapi32.GetSidSubAuthorityCount(sid)[0]
            return advapi32.GetSidSubAuthority(sid, count - 1)[0] if count else None
        finally:
            kernel32.CloseHandle(token)
    finally:
        if pid != 0:
            kernel32.CloseHandle(process)


def integrity(pid: int) -> int | None:
    """A process's integrity level (0x2000 normal, 0x3000 administrator, 0x4000 system; 0 = winhand
    itself); None when Windows does not tell. Remembered for a few seconds."""
    now = time.monotonic()
    known = _levels.get(pid)
    if known and (pid == 0 or now - known[0] < 5):
        return known[1]
    try:
        level = _read_integrity(pid)
    except (OSError, AttributeError, ValueError):
        level = None
    if len(_levels) > 256:
        _levels.clear()
    _levels[pid] = (now, level)
    return level


def is_elevated(pid: int) -> bool:
    """True when a process runs at a higher integrity level than winhand (as administrator): Windows
    then drops winhand's clicks, keys and UI Automation commands to its windows (UIPI)."""
    if not IS_WINDOWS or not pid:
        return False
    mine, theirs = integrity(0), integrity(pid)
    return mine is not None and theirs is not None and theirs > mine


def admin_error(window: dict) -> DesktopError:
    title = window.get("title") or "(untitled)"
    program = window.get("process") or f"process {window.get('pid')}"
    return DesktopError(
        f"The window {title[:80]!r} belongs to {program}, which runs as administrator: Windows does not let "
        "a normal program send it clicks, keys or UI Automation commands (they would be silently dropped). "
        "Ask the person at the machine to do this step, or to reopen that program without administrator "
        "rights. screenshot and ocr can still read it."
    )


def _window_facts(hwnd) -> dict:
    import psutil

    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    try:
        process = psutil.Process(pid.value).name()
    except psutil.Error:
        process = ""
    return {"hwnd": int(hwnd or 0), "title": _title(hwnd), "process": process, "pid": pid.value}


def root_window_at(x: int, y: int) -> int:
    """The top-level window at a screen point (0 when none)."""
    hwnd = user32.WindowFromPoint(wintypes.POINT(x, y))
    return int(user32.GetAncestor(hwnd, 2) or 0) if hwnd else 0  # GA_ROOT


def belongs_at(x: int, y: int, top: int) -> bool:
    """Whether the window at a screen point is top-level window `top` or one of its open menus and
    popups (menus_of): the windows its controls live in, where a real click meant for one of them may
    land. The same process is not enough (compared until 2026-12-12): another window of the program
    may lie there."""
    at = root_window_at(x, y)
    return bool(at) and (at == top or at in menus_of(top))


# ------------------------------------------------------- who may be operated

_OWN_PROGRAMS = {"winhand.exe", "winhanddesktop.exe"}
_HOSTS = {"py.exe", "pyw.exe", "uv.exe"}  # and python*.exe: winhand's dialogs when run from source


def is_own(pid: int, process: str) -> bool:
    """A window of winhand itself: its approval dialog, a confirmation it asked for, its app."""
    if not pid:
        return False
    name = (process or "").lower()
    if pid == os.getpid() or name in _OWN_PROGRAMS:
        return True
    if name in _HOSTS or name.startswith("python"):
        import psutil

        try:
            command = " ".join(psutil.Process(pid).cmdline())
        except psutil.Error:
            return False
        return "winhand" in command and "secret-dialog" in command
    return False


_descriptions: dict[str, str] = {}


def _file_description(path: str) -> str:
    """The FileDescription of an executable's version information ('' when it has none)."""
    if not path or not IS_WINDOWS:
        return ""
    if path in _descriptions:
        return _descriptions[path]
    text = ""
    try:
        version = ctypes.WinDLL("version")
        size = version.GetFileVersionInfoSizeW(path, None)
        if size:
            data = ctypes.create_string_buffer(size)
            if version.GetFileVersionInfoW(path, 0, size, data):
                pointer, length = ctypes.c_void_p(), wintypes.UINT()
                if version.VerQueryValueW(data, "\\VarFileInfo\\Translation", ctypes.byref(pointer), ctypes.byref(length)) and length.value >= 4:  # fmt: skip
                    language, codepage = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_ushort * 2)).contents
                    key = f"\\StringFileInfo\\{language:04x}{codepage:04x}\\FileDescription"
                    if (
                        version.VerQueryValueW(data, key, ctypes.byref(pointer), ctypes.byref(length))
                        and length.value
                    ):
                        text = ctypes.wstring_at(pointer.value, length.value).rstrip("\0").strip()
    except (OSError, AttributeError, ValueError):
        text = ""
    if len(_descriptions) > 256:
        _descriptions.clear()
    _descriptions[path] = text
    return text


def _hosted_app(frame) -> int:
    """The process of the app inside an ApplicationFrameHost window (UWP), or 0."""
    frame_pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(frame, ctypes.byref(frame_pid))
    found: list[int] = []

    def callback(child, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(child, ctypes.byref(pid))
        if pid.value and pid.value != frame_pid.value:
            found.append(pid.value)
            return False
        return True

    user32.EnumChildWindows(frame, WNDENUMPROC(callback), 0)
    return found[0] if found else 0


def app_of(hwnd):
    """The program a top-level window belongs to, as approvals.App (UWP apps: the hosted app)."""
    import psutil

    from .approvals import CONSOLE_CLASSES, App

    facts = _window_facts(hwnd)
    pid, process = facts["pid"], facts["process"]
    if process.lower() == "applicationframehost.exe":
        inner = _hosted_app(hwnd)
        if inner:
            try:
                pid, process = inner, psutil.Process(inner).name()
            except psutil.Error:
                pass
    try:
        path = psutil.Process(pid).exe()
    except psutil.Error:
        path = ""
    console = _class(hwnd) in CONSOLE_CLASSES
    return App(process.lower(), _file_description(path), facts["title"], pid, console)


def _root(hwnd) -> int:
    handle = (hwnd.value or 0) if isinstance(hwnd, ctypes.c_void_p) else int(hwnd or 0)
    return int(user32.GetAncestor(handle, 2) or handle)  # GA_ROOT


def refuse_own(hwnd) -> dict:
    """Refuse WinHand's own windows (never operated, whatever the approvals); the window's facts."""
    facts = _window_facts(_root(hwnd))
    if is_own(facts["pid"], facts["process"]):
        from .approvals import NotOperable

        raise NotOperable(
            f"The window {facts['title'][:80]!r} is WinHand's own (its approval dialog, a confirmation it "
            "asked for, or its app): desktop tools never operate it; only the person at the machine answers it."
        )
    return facts


def require_operable(hwnd, what: str) -> None:
    """Refuse (nothing sent) to operate the window's program: winhand's own windows, programs
    running as administrator, and - with approval on - terminals and programs the person has not
    allowed (asking them first, see approvals.py). `what` describes the action for that dialog."""
    root = _root(hwnd)
    facts = refuse_own(root)
    if is_elevated(facts["pid"]):
        raise admin_error(facts)
    from . import approvals

    if approvals.enabled() or facts["process"].lower() in approvals.PROTECTED_EXES:
        app = app_of(root)
        if not app.exe:  # the process is gone or cannot be read: whose window it is stays unknown
            raise approvals.NotOperable(
                f"Cannot tell which program owns the window {facts['title'][:80]!r} (it may be closing). "
                "Nothing was sent; take a new screenshot and try again."
            )
        approvals.check(app, what, before=_before_asking(app, what))


def _before_asking(app, what: str):
    """What approvals.check calls before the person is asked to allow a program (`new`: a dialog
    would open now). The dialog stays on top of their windows and takes the keyboard: not while the
    screen is locked (nobody could see or answer it; said at once), not after the stop keys, and
    not under their hands while they use the mouse or keyboard (presence.asking). Only when a new
    dialog would open: one that is open already is theirs to answer, and their way to it is no
    reason to refuse the call that waits for it. approvals.check asks at the moment it decides, so
    no dialog opens that this did not see coming."""
    from . import presence

    def before(new: bool) -> None:
        require_desktop()
        if new:
            presence.asking(what, so_far=f"they were not asked to allow {app.exe}, nothing was done")

    return before


def _on_screen(x: int, y: int) -> bool:
    return bool(user32.MonitorFromPoint(wintypes.POINT(x, y), 0))  # MONITOR_DEFAULTTONULL


def window_at(x: int, y: int) -> int:
    """The top-level window input aimed at a screen point would go to (0 when none is there);
    refused for a point outside every screen."""
    if not _on_screen(x, y):  # Windows would move it to the nearest screen's edge, onto whatever is there
        raise DesktopError(
            f"({x}, {y}) is outside every screen; nothing was sent. Take a screenshot for coordinates."
        )
    return root_window_at(x, y)


def check_window_at(x: int, y: int, what: str = "") -> int:
    """Refuse input aimed at a point whose window may not be operated (see require_operable).
    Returns that window (0 when none is there)."""
    root = window_at(x, y)
    if root:
        require_operable(root, what or f"点击 ({x}, {y})")
    return root


def window_in_front() -> int:
    """The window keys and text would go to; refused while there is none."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:  # Windows is between two windows: where the keys would go is unknown
        raise DesktopError(
            "no window is in front right now; nothing was sent. Bring one to the front "
            "(window action='focus') or click into it, then send the keys again."
        )
    return int(getattr(hwnd, "value", hwnd))


def check_foreground(what: str = "") -> int:
    """Refuse keys or text while a window that may not be operated has the keyboard. Returns it."""
    hwnd = window_in_front()
    require_operable(hwnd, what or "按键")
    return hwnd


def _taskbar() -> int:
    taskbar = user32.FindWindowW("Shell_TrayWnd", None)
    return int(getattr(taskbar, "value", taskbar) or 0)


def check_shell(what: str) -> int:
    """Windows-key combinations go to the shell (explorer.exe, which owns the taskbar)."""
    taskbar = _taskbar()
    if taskbar:
        require_operable(taskbar, what)
    return taskbar


def checks() -> list[dict]:
    """For sys_info(checks=true): what keeps the desktop tools from working right now."""
    if not IS_WINDOWS:
        return []
    out = []
    state = desktop_state()
    if state != "ok":
        out.append({"check": "desktop", "ok": False, "detail": state, "fix": DESKTOP_MESSAGES[state]})
    try:
        admins = [w for w in windows() if w.get("admin")]
    except (DesktopError, OSError):
        admins = []
    if admins:
        names = "; ".join(f"{w['title'][:40]!r} ({w['process']})" for w in admins[:10])
        out.append(
            {
                "check": "admin_windows",
                "ok": False,
                "detail": f"{len(admins)} window(s) of programs running as administrator: {names}",
                "fix": "winhand can look at them (screenshot, ocr) but not click or type into them; the person "
                "at the machine operates them, or reopens the program without administrator rights",
            }
        )
    mine = integrity(0)
    if mine is not None and mine >= 0x3000:
        out.append({"check": "winhand_elevated", "ok": True, "detail": "winhand runs as administrator"})
    return out


# ---------------------------------------------------------------- monitors


def monitors() -> list[dict]:
    _require_windows()
    _dpi_aware()
    found: list[dict] = []

    def callback(handle, _dc, _rect, _data):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        user32.GetMonitorInfoW(handle, ctypes.byref(info))
        r = info.rcMonitor
        found.append(
            {
                "index": len(found),
                "left": r.left,
                "top": r.top,
                "width": r.right - r.left,
                "height": r.bottom - r.top,
                "primary": bool(info.dwFlags & 1),
                "device": info.szDevice,
            }
        )
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(callback), 0)
    return found


def _virtual_screen() -> tuple[int, int, int, int]:
    return (
        user32.GetSystemMetrics(76),  # SM_XVIRTUALSCREEN
        user32.GetSystemMetrics(77),
        user32.GetSystemMetrics(78),  # SM_CXVIRTUALSCREEN
        user32.GetSystemMetrics(79),
    )


# ----------------------------------------------------------------- windows


def _title(hwnd) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


def _class(hwnd) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buffer, 256)
    return buffer.value


WS_EX_NOACTIVATE = 0x08000000
GWL_EXSTYLE = -20


def host_kind(class_name) -> str:
    if class_name in ("ApplicationFrameWindow", "Windows.UI.Core.CoreWindow", "WinUIDesktopWin32WindowClass"):
        return "xaml"
    if class_name.startswith("Chrome_WidgetWin_"):
        return "chromium"
    if class_name.startswith("HwndWrapper["):
        return "wpf"
    return "win32"


def _on_current_desktop(hwnd) -> bool:
    try:
        import comtypes
        from comtypes.client import CreateObject

        class IVirtualDesktopManager(comtypes.IUnknown):
            _iid_ = comtypes.GUID("{A5CD92FF-29BE-454C-8D04-D82879FB3F1B}")
            _methods_ = [comtypes.COMMETHOD([], comtypes.HRESULT, "IsWindowOnCurrentVirtualDesktop",
                (["in"], wintypes.HWND, "hwnd"), (["out"], ctypes.POINTER(wintypes.BOOL), "current"))]  # fmt: skip

        # COM stays initialized on this thread, as on the UI Automation worker: uninitializing it here
        # let the manager be released after CoUninitialize, an access violation (CI, 2026-11-24)
        try:
            comtypes.CoInitializeEx(0)  # COINIT_MULTITHREADED; S_FALSE when the thread already has it
        except OSError:
            pass  # RPC_E_CHANGED_MODE: the thread already has COM in the other apartment model
        manager = CreateObject("{AA509086-5CA9-4C25-8F95-589D3C07B48A}", interface=IVirtualDesktopManager)
        return bool(manager.IsWindowOnCurrentVirtualDesktop(hwnd))
    except Exception:  # COM failure: treat the window as being on the current desktop
        return True


class _Held:
    """What the guards on one top-level window share: how many there are, what the first one
    changed (WS_EX_NOACTIVATE added; whether the window was disabled before, None when untouched),
    and whether the changes are on the window (False: Windows did not take one)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.count, self.added, self.disabled = 0, False, None
        self.on = False


# top-level window -> what its guards share. Kept for the life of the process: taking an entry out
# while another thread is about to use it is the race this is here to end, and it is a few numbers.
_held: dict[int, _Held] = {}
_held_lock = threading.Lock()
GUARD_WAIT_S = 5.0  # a guard waits this long for another one's changes to the same window
NO_GUARD = (
    "BACKGROUND_UNAVAILABLE: Windows did not take the change that keeps this window from coming to "
    "the front while one of its controls is worked, and the window is behind another one; nothing "
    "was done. window(action='focus') on it first (that waits for the person to be idle), then "
    "this again"
)


class BackgroundGuard:
    """While a control of a window behind the person's is worked: the window cannot be activated
    (WS_EX_NOACTIVATE) and, for the hosts that take the foreground on their own (XAML, Chromium), is
    disabled. Guards on one window overlap (an action still waiting for the program's answer keeps
    its guard up to uia.GUARD_CAP_S while the next one begins): the first puts the changes on, the
    last takes them off. Each for itself until 2026-12-12, the second took the "disabled" it found
    for the window's own state; when the first then ended before it, the window was enabled in the
    middle of the second action and left disabled for good at its end."""

    def __init__(self, hwnd):
        self.hwnd, self.host = hwnd, "win32"
        self.held: _Held | None = None
        self.released = False
        self.lock = threading.Lock()

    def apply(self):
        if not IS_WINDOWS:
            return
        self.top = user32.GetAncestor(self.hwnd, 2) or self.hwnd
        self.host = host_kind(_class(self.top))
        key = int(getattr(self.top, "value", self.top) or 0)
        with _held_lock:
            held = _held.setdefault(key, _Held())
        # the changes are sent to the window: one that hangs holds the first guard here, and the
        # next one is told so instead of waiting behind it without end
        if not held.lock.acquire(timeout=GUARD_WAIT_S):
            raise DesktopError(
                "the window does not answer: another action on it is still waiting for it; nothing was done"
            )
        try:
            if held.count:
                # Another action's guard is on the window: it stays as that one made it. One that
                # Windows did not take let that action through because its window was in front; for
                # this one it is no guard once the window is behind another. (It counted as one
                # until the fourth review of 2026-12-12.)
                if not held.on and not in_front(key):
                    raise BackgroundUnavailable(NO_GUARD)
                held.count += 1
            else:
                held.added, held.disabled, held.on = False, None, False
                try:
                    on = True
                    if _on_current_desktop(self.top):
                        style = user32.GetWindowLongPtrW(self.top, GWL_EXSTYLE)
                        if not style & WS_EX_NOACTIVATE:
                            user32.SetWindowLongPtrW(self.top, GWL_EXSTYLE, style | WS_EX_NOACTIVATE)
                            on = held.added = bool(
                                user32.GetWindowLongPtrW(self.top, GWL_EXSTYLE) & WS_EX_NOACTIVATE
                            )
                    if self.host in ("xaml", "chromium"):
                        held.disabled = bool(user32.EnableWindow(self.top, False))
                        on = on and not user32.IsWindowEnabled(self.top)
                    if not on and not in_front(key):
                        # Windows did not take a change, and the window is behind another: worked
                        # now, nothing keeps it from coming to the front. In front it has nothing to
                        # take: holds() looks again right before the control is worked. (Until the
                        # third review of 2026-12-12 a change that did not take was only not undone
                        # later: the action went on unguarded.)
                        raise BackgroundUnavailable(NO_GUARD)
                    held.on = on
                except BaseException:
                    # Counted before the changes until the second review of 2026-12-12: a guard that
                    # failed here was never released, and every later one on the window took the
                    # count it left for a guard still on and did nothing.
                    self._undo(held)
                    raise
                held.count = 1
            self.held = held
        finally:
            held.lock.release()

    def _undo(self, held: _Held) -> None:
        if held.added:
            style = user32.GetWindowLongPtrW(self.top, GWL_EXSTYLE)
            user32.SetWindowLongPtrW(self.top, GWL_EXSTYLE, style & ~WS_EX_NOACTIVATE)
        if held.disabled is not None:
            user32.EnableWindow(self.top, not held.disabled)
        held.added, held.disabled, held.on = False, None, False

    def holds(self) -> bool:
        """Whether the window is still kept from coming to the front: the changes are on it, or it
        is the one in front, which has nothing to take. Asked right before the control is worked
        (uia._guarded): a guard Windows did not take let the action through while its window was in
        front, and the call may have waited for its turn since, the person switched to another
        window by now (not looked at again until the fourth review of 2026-12-12)."""
        if not IS_WINDOWS or self.held is None:
            return True
        return self.held.on or in_front(int(getattr(self.top, "value", self.top) or 0))

    def release(self):
        if not IS_WINDOWS:
            return
        with self.lock:
            if self.released or self.held is None:
                return
            self.released = True
        held = self.held
        with held.lock:
            held.count -= 1
            if not held.count:  # the last guard on the window puts it back
                self._undo(held)


def background_ok(w: dict) -> bool:
    """A ui action on window w may go on while the person uses the machine (presence.acting with
    background=True): it runs under BackgroundGuard, takes no foreground and sends no input. Not when
    the person works in w itself or in a window of its owner chain (w's dialog, or the window w is a
    dialog of), and not for WPF, whose controls take the focus themselves. Another window of the same
    program is not theirs to give way for (2026-12-12; until then the processes were compared, so
    every Store app, sharing one host process, counted as the one in front)."""
    if not IS_WINDOWS or host_kind(w.get("class") or "") == "wpf":
        return False
    front = user32.GetForegroundWindow()
    return not front or root_owner(front) != root_owner(w["hwnd"])


WS_EX_TOPMOST = 0x00000008


def quiet_window_action(w: dict, action: str) -> bool:
    """Moving or minimizing window w does not disturb the person, so it need not wait for them
    (presence.acting with background=True): neither activates a window that is not in front
    (_window_act), and w stays behind theirs. Only an ordinary window behind the person's: not the
    one in front nor of its owner chain, not topmost (it would lie over theirs wherever it goes), and
    for a move not minimized or maximized (that restores it first; restore, maximize and close still
    wait: close may open a save dialog in front) and below theirs in z-order: a window that is not
    topmost can still lie above the one in front (shown without being activated), and moved it
    keeps that place (SWP_NOZORDER) and would cover theirs."""
    if not IS_WINDOWS or action not in ("move", "minimize"):
        return False
    hwnd = w["hwnd"]
    front = int(user32.GetForegroundWindow() or 0)
    if front and root_owner(front) == root_owner(hwnd):
        return False
    if user32.GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE) & WS_EX_TOPMOST:
        return False
    if action == "minimize":
        return True
    handle = wintypes.HWND(hwnd)
    if user32.IsIconic(handle) or user32.IsZoomed(handle):
        return False
    return not front or _below(hwnd, front)


def _below(hwnd: int, other: int) -> bool:
    """Whether top-level window hwnd lies below `other` in z-order. Only when both are found among
    the top-level windows, `other` first: unknown is not below (a window that was not found at all
    passed for below until the second review of 2026-12-12, once the other one had been seen)."""
    seen: list[int] = []

    def each(found, _):
        if int(found or 0) in (hwnd, other):
            seen.append(int(found))
        return len(seen) < 2

    user32.EnumWindows(WNDENUMPROC(each), 0)  # front to back
    return seen == [other, hwnd]


def root_owner(hwnd: int) -> int:
    """The window at the top of hwnd's owner chain, hwnd itself when nothing owns it: a dialog or
    popup shares it with the window it belongs to (GA_ROOTOWNER)."""
    if not IS_WINDOWS:
        return hwnd
    return int(user32.GetAncestor(wintypes.HWND(hwnd), 3) or hwnd)


def in_front(hwnd: int) -> bool:
    """Whether this top-level window is the one in front, which keys and text go to."""
    if not IS_WINDOWS:
        return False
    front = user32.GetForegroundWindow()
    return bool(front) and int(user32.GetAncestor(front, 2) or front) == hwnd  # GA_ROOT


def _uncovered(rect: tuple[int, int, int, int], covers) -> list[tuple[int, int, int, int]]:
    """The parts of rect (left, top, right, bottom) that none of the rectangles in covers lies over."""
    parts = [rect] if rect[0] < rect[2] and rect[1] < rect[3] else []
    for c_left, c_top, c_right, c_bottom in covers:
        rest = []
        for left, top, right, bottom in parts:
            if c_left >= right or c_right <= left or c_top >= bottom or c_bottom <= top:
                rest.append((left, top, right, bottom))
                continue
            if c_top > top:
                rest.append((left, top, right, c_top))
            if c_bottom < bottom:
                rest.append((left, c_bottom, right, bottom))
            band = (max(top, c_top), min(bottom, c_bottom))
            if c_left > left:
                rest.append((left, band[0], c_left, band[1]))
            if c_right < right:
                rest.append((c_right, band[0], right, band[1]))
        parts = rest
        if not parts:
            break
    return parts


def _cover_of(hwnd) -> tuple[int, int, int, int] | None:
    """The rectangle a window hides what lies below it with; None for one that hides nothing:
    not shown, minimized, cloaked, click-through or translucent."""
    if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or _cloaked(hwnd):
        return None
    style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    if style & 0x00000020:  # WS_EX_TRANSPARENT
        return None
    if style & 0x00080000:  # WS_EX_LAYERED
        alpha, flags = wintypes.BYTE(), wintypes.DWORD()
        if not user32.GetLayeredWindowAttributes(hwnd, None, ctypes.byref(alpha), ctypes.byref(flags)):
            return None  # drawn with UpdateLayeredWindow: its own shape and transparency
        if flags.value & 0x1 or (flags.value & 0x2 and alpha.value < 255):  # LWA_COLORKEY, LWA_ALPHA
            return None
    r = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)) or r.right <= r.left or r.bottom <= r.top:
        return None
    return (r.left, r.top, r.right, r.bottom)


def out_of_sight(hwnd: int) -> str | None:
    """Whether nothing of this top-level window can be seen: "minimized", "covered" (the windows
    above it lie over all of it that is on the screen), "unknown" (it has no rectangle or is not
    among the top-level windows: closed meanwhile?) or None: some of it is in sight. Judged as
    Chromium judges its own windows (ui/aura/native_window_occlusion_tracker_win.cc and
    gfx::IsWindowVisibleAndFullyOpaque, read 2026-12-12): the windows above it in z-order count
    with their whole rectangle unless they are hidden, minimized, cloaked, click-through or
    translucent. Chromium leaves out a few more (tool windows, other programs' popups, windows with
    a shaped region); they count here, so that this says covered rather once too often than once
    too rarely."""
    if not IS_WINDOWS:
        return None
    _dpi_aware()
    top = wintypes.HWND(hwnd)
    if user32.IsIconic(top):
        return "minimized"
    r = RECT()
    if not user32.GetWindowRect(top, ctypes.byref(r)):
        return "unknown"
    left, upper = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)  # SM_XVIRTUALSCREEN, Y
    right, lower = left + user32.GetSystemMetrics(78), upper + user32.GetSystemMetrics(79)
    covers: list[tuple[int, int, int, int]] = []
    reached = []

    def each(other, _):
        if int(other or 0) == hwnd:
            reached.append(True)
            return False  # everything after it lies below it
        cover = _cover_of(wintypes.HWND(other))
        if cover:
            covers.append(cover)
        return True

    user32.EnumWindows(WNDENUMPROC(each), 0)  # front to back
    if not reached:
        return "unknown"
    seen = _uncovered(
        (max(r.left, left), max(r.top, upper), min(r.right, right), min(r.bottom, lower)), covers
    )
    return None if seen else "covered"


@contextlib.contextmanager
def background(hwnd):
    guard = BackgroundGuard(hwnd)
    try:
        guard.apply()
        yield guard
    finally:
        guard.release()


def _rect(hwnd) -> dict:
    r = RECT()
    # extended frame bounds: the visible window without the invisible resize border
    if dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        user32.GetWindowRect(hwnd, ctypes.byref(r))
    return {"left": r.left, "top": r.top, "width": r.right - r.left, "height": r.bottom - r.top}


def _cloaked(hwnd) -> bool:
    value = wintypes.DWORD()
    return dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(value), ctypes.sizeof(value)) == 0 and bool(
        value.value
    )


def windows() -> list[dict]:
    """Top-level windows a person can see or restore from the taskbar, front to back."""
    _require_windows()
    _dpi_aware()
    import psutil

    foreground = user32.GetForegroundWindow()
    out: list[dict] = []

    def callback(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or _cloaked(hwnd):
            return True
        title = _title(hwnd)
        ex_style = user32.GetWindowLongW(hwnd, -20)
        if not title or ex_style & 0x00000080:  # WS_EX_TOOLWINDOW
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        try:
            process = psutil.Process(pid.value).name()
        except psutil.Error:
            process = ""
        rect = _rect(hwnd)
        entry = {
            "hwnd": int(hwnd),
            "title": title,
            "process": process,
            "pid": pid.value,
            "class": _class(hwnd),
            # an owned window is a dialog, tooltip or popup of another one
            "owned": bool(user32.GetWindow(hwnd, 4)),  # GW_OWNER
            **rect,
            "minimized": bool(user32.IsIconic(hwnd)),
            "maximized": bool(user32.IsZoomed(hwnd)),
            "foreground": hwnd == foreground,
        }
        if is_elevated(pid.value):
            entry["admin"] = True  # runs as administrator: look, but no clicks or keys
        approval = _approval_of(hwnd, pid.value, process, entry["class"])
        if approval:
            entry["approval"] = approval
        out.append(entry)
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return out


def shows_window(pids: set[int]) -> bool:
    """Whether one of these processes has a window on the screen: top-level, visible, not cloaked
    and not empty. A dialog that only started has none yet."""
    _require_windows()
    found = False

    def callback(hwnd, _):
        nonlocal found
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd) and not _cloaked(hwnd):
            rect = _rect(hwnd)
            found = rect["width"] > 0 and rect["height"] > 0
        return not found

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return found


def top_level_handles() -> set[int]:
    """Handles of the visible top-level windows, without their details (fast enough for every run)."""
    _require_windows()
    found: set[int] = set()

    def callback(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            found.add(int(hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return found


def flash(hwnd: int) -> None:
    """Flash a window's taskbar button until it comes to the front, to draw the person's eye."""
    _require_windows()

    class FLASHWINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("hwnd", wintypes.HWND),
            ("dwFlags", wintypes.DWORD),
            ("uCount", wintypes.UINT),
            ("dwTimeout", wintypes.DWORD),
        ]

    info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), wintypes.HWND(hwnd), 0x3 | 0xC, 0, 0)  # ALL | TIMERNOFG
    user32.FlashWindowEx(ctypes.byref(info))


def _approval_of(hwnd, pid: int, process: str, kind: str) -> str | None:
    """What operating this window needs: winhand (never), or with approval on always | session |
    denied | terminal | ask."""
    if is_own(pid, process):
        return "winhand"
    from . import approvals

    if not process or (not approvals.enabled() and process.lower() not in approvals.PROTECTED_EXES):
        return None
    exe = process.lower()
    if exe == "applicationframehost.exe":
        exe = app_of(hwnd).exe
    return approvals.status(exe, kind in approvals.CONSOLE_CLASSES)


def _thread_active(hwnd: int) -> int:
    """The active window of the thread that window hwnd belongs to (0: none, or it cannot be read)."""
    thread = user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), None)
    info = GUITHREADINFO()
    info.cbSize = ctypes.sizeof(GUITHREADINFO)
    if not thread or not user32.GetGUIThreadInfo(thread, ctypes.byref(info)):
        return 0
    return int(info.hwndActive or 0)


def _owns(top: int, hwnd: int) -> bool:
    """Whether top-level window `top` owns hwnd, directly or through the windows in between (its
    dialog, a dialog of that one)."""
    for _ in range(16):  # an owner chain is a few windows long; a broken one must not loop
        hwnd = int(user32.GetWindow(wintypes.HWND(hwnd), 4) or 0)  # GW_OWNER
        if not hwnd or hwnd == top:
            return bool(hwnd)
    return False


def _same_family(a: int, b: int) -> bool:
    """A window and its dialogs: one of the two is the other, or owns it. Two windows that only
    share an owner are not (the forms of a Delphi program, all owned by its hidden application
    window): the same root owner made them one family where a menu was looked for, until the third
    review of 2026-12-12."""
    return a == b or _owns(a, b) or _owns(b, a)


def _menu_belongs(menu: int, top: int, in_front: bool) -> bool:
    """Whether the classic menu in window `menu` (#32768) is open in top-level window `top` or one
    of its family (_same_family). The nearest window of its owner chain that shows says so: the
    window it was opened in. A menu nothing owns, or one opened from a hidden helper window
    (Delphi), is the menu of the window its thread is active in, and only while `top` or one of its
    family is the one in front; when that cannot be read, of none (a real click is not sent on a
    guess)."""
    shown = menu
    for _ in range(16):
        shown = int(user32.GetWindow(wintypes.HWND(shown), 4) or 0)  # GW_OWNER
        if not shown or user32.IsWindowVisible(wintypes.HWND(shown)):
            break
    else:
        shown = 0
    if shown:
        return _same_family(shown, top)
    if not in_front:
        return False
    active = _thread_active(menu)
    return bool(active) and _same_family(active, top)


def menus_of(top: int) -> list[int]:
    """Open menus and caption-less popups of a window that live in their own top-level windows:
    Win32 menus (#32768) of its process that are open in it (_menu_belongs), and popups it owns
    (drop-downs), but no tooltips. Any menu of the process until 2026-12-12: since a window behind
    another of its own program is worked in the background (background_ok), that handed it the menu
    the person has open in the other one. And any menu of the process while the window was in front,
    until the second review of that day: also one that another window of the program provably
    owned. And a menu open in another form of a Delphi program, whose forms share a hidden owner,
    until the third."""
    if not IS_WINDOWS:
        return []
    owner_pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(wintypes.HWND(top), ctypes.byref(owner_pid))
    front = int(user32.GetForegroundWindow() or 0)
    in_front = bool(front) and _same_family(front, top)
    found: list[int] = []

    def callback(hwnd, _):
        if hwnd == top or not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value != owner_pid.value:
            return True
        kind = _class(hwnd)
        caption = user32.GetWindowLongW(hwnd, -16) & 0x00C00000 == 0x00C00000  # WS_CAPTION
        owned = user32.GetWindow(hwnd, 4) == top  # GW_OWNER
        if kind == "#32768":
            if _menu_belongs(int(hwnd), top, in_front):
                found.append(int(hwnd))
        elif owned and not caption and kind != "tooltips_class32":
            found.append(int(hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return found


# Popups that belong to a program but are not where its controls live.
_POPUP_CLASSES = {"tooltips_class32", "#32768", "SysShadow", "Xaml_WindowedPopupClass", "Chrome_WidgetWin_2"}


def _main_like(w: dict) -> bool:
    big = w.get("width", 0) * w.get("height", 0) >= 40_000  # 200 x 200
    return not w.get("owned") and w.get("class") not in _POPUP_CLASSES and big


def rank_windows(candidates: list[dict], selector: str) -> dict | None:
    """The window a selector means, from windows listed front to back.

    A process name prefers that program's main window (not owned, not a tooltip or menu, not
    tiny) over its popups; a title prefers an exact match, then a prefix, then any part, and
    within that main windows. Ties go to the frontmost."""
    needle = selector.lower()
    best: tuple | None = None
    chosen = None
    for order, w in enumerate(candidates):
        process = w.get("process", "").lower()
        title = w.get("title", "").lower()
        if needle in (process, process.removesuffix(".exe")):
            tier = 4
        elif title == needle:
            tier = 3
        elif title.startswith(needle):
            tier = 2
        elif needle in title:
            tier = 1
        else:
            continue
        key = (tier, _main_like(w), -order)
        if best is None or key > best:
            best, chosen = key, w
    return chosen


def find_window(selector: str | int) -> dict:
    """A window by handle, title or process name ("notepad.exe"); see rank_windows."""
    candidates = windows()
    if isinstance(selector, int) or (isinstance(selector, str) and selector.isdigit()):
        for w in candidates:
            if w["hwnd"] == int(selector):
                return w
        raise DesktopError(f"no visible window with handle {selector}")
    found = rank_windows(candidates, str(selector))
    if found is not None:
        return found
    programs = ", ".join(list(dict.fromkeys(w["process"].lower() for w in candidates if w["process"]))[:10])
    raise DesktopError(f"no window matches {selector!r}; visible programs: {programs}")


VK_NONAME = 0xFC


def _unlock_foreground() -> None:
    """Windows lets the process that sent the latest input set the foreground window. The key sent
    for that is one no program acts on (VK_NONAME, as the Cua driver does, inject.rs
    force_foreground_assisted), not Alt as before 2026-12-12: a tapped Alt lights the menu bar of the
    window the person is in, and their next letter opens a menu. It carries winhand's mark
    (presence.TAG), so whoever listens to raw input can tell it from the person's."""
    from . import presence

    events = (INPUT * 2)()
    for event, flags in zip(events, (0, 0x0002), strict=True):  # down, KEYEVENTF_KEYUP
        event.type = 1
        event.u.ki = KEYBDINPUT(VK_NONAME, 0, flags, 0, presence.TAG)
    sent = user32.SendInput(2, events, ctypes.sizeof(INPUT))
    if sent == 1:  # down without up: the key is not left held
        user32.SendInput(1, (INPUT * 1)(events[1]), ctypes.sizeof(INPUT))
    if sent:  # 0: Windows blocked it (an elevated window is in front)
        presence.note_sent()  # only what went out makes the next input seen winhand's own


def _force_foreground(hwnd) -> bool:
    """Bring a window to the front. True: it is in front now. Raises OwnerBusy when a window of
    another program came to the front meanwhile: the person chose it, it stays."""
    target = int(getattr(hwnd, "value", hwnd) or 0)  # a wintypes.HWND never equals the handle as a number
    hwnd = wintypes.HWND(target)
    was = user32.GetForegroundWindow()
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    if user32.GetForegroundWindow() == target:
        return True
    # Windows only lets the process that owns the foreground hand it over. Sharing the input
    # queue of the current foreground thread (and the target's) makes this thread count as it.
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    me = kernel32.GetCurrentThreadId()
    foreground = user32.GetForegroundWindow()
    threads = {
        t
        for t in (
            user32.GetWindowThreadProcessId(foreground, None) if foreground else 0,
            user32.GetWindowThreadProcessId(hwnd, None),
        )
        if t and t != me
    }
    for thread in threads:
        user32.AttachThreadInput(me, thread, True)
    try:
        _unlock_foreground()
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        for thread in threads:
            user32.AttachThreadInput(me, thread, False)
    time.sleep(0.15)
    # While one window hands over to another Windows reports none in front (GetForegroundWindow's
    # documentation): that moment is waited out, or the window the person is switching to would
    # pass for "nobody in front". Still none after it: nobody holds the foreground.
    settled = time.monotonic() + 0.3
    while not (now := user32.GetForegroundWindow()) and time.monotonic() < settled:
        time.sleep(0.03)
    if now == target:
        return True
    if now and now != was and root_owner(now) != root_owner(target):
        # neither the window that was in front nor the target or a dialog of it: someone switched in
        # these 150 ms. Forcing the target forward now would take the window they just chose.
        raise OwnerBusy(
            "owner_active: another window came to the front while this one was being brought forward "
            "(the person switched to it?); it was left in front, and nothing was clicked or typed"
        )
    user32.SwitchToThisWindow(hwnd, True)
    time.sleep(0.2)
    return user32.GetForegroundWindow() == target


_WINDOW_ACTIONS = {
    "focus": "切到前台",
    "minimize": "最小化窗口",
    "maximize": "最大化窗口",
    "restore": "还原窗口",
    "close": "关闭窗口",
    "move": "移动或缩放窗口",
}


def window_action(
    selector: str | int,
    action: str,
    left: int | None = None,
    top: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> dict:
    _require_windows()
    w = find_window(selector)
    hwnd = wintypes.HWND(w["hwnd"])
    if action == "focus":
        require_desktop()
    from . import presence

    # moving or minimizing a window behind the person's waits for nobody; the rest gives way, and
    # before the person is asked to allow the program: a dialog is not put before someone who is
    # typing (it was until 2026-12-12, for up to 40 s, and only then came owner_active)
    with presence.acting(f"window {action}", background=quiet_window_action(w, action)) as said:
        if action in _WINDOW_ACTIONS:
            require_operable(hwnd, _WINDOW_ACTIONS[action])
            # They may have come back while they were asked, or made this window the one they work
            # in: a move or minimize that was quiet when it began is judged again, and waits for
            # them if it no longer is (judged once, before the dialog, until the second review of
            # 2026-12-12: the window they had switched to meanwhile was minimized under them).
            presence.again(f"window {action}", background=quiet_window_action(w, action))
        return {**_window_act(w, hwnd, action, left, top, width, height), **said}


def _window_act(w: dict, hwnd, action: str, left, top, width, height) -> dict:
    behind = w["hwnd"] != user32.GetForegroundWindow()
    if behind and (
        action == "restore" or action == "move" and (user32.IsIconic(hwnd) or user32.IsZoomed(hwnd))
    ):
        placement = WINDOWPLACEMENT()
        placement.length = ctypes.sizeof(WINDOWPLACEMENT)
        if not user32.GetWindowPlacement(hwnd, ctypes.byref(placement)):
            raise ctypes.WinError(ctypes.get_last_error())
        placement.showCmd = 4  # SW_SHOWNOACTIVATE
        if not user32.SetWindowPlacement(hwnd, ctypes.byref(placement)):
            raise ctypes.WinError(ctypes.get_last_error())
    if action == "focus":
        ok = _force_foreground(hwnd)
        if not ok:
            raise DesktopError(
                "Windows refused to bring the window forward (a full-screen app or a UAC prompt?)"
            )
    elif action == "minimize":
        user32.ShowWindow(hwnd, 7 if behind else 6)
    elif action == "maximize":
        if behind:
            with background(hwnd):
                user32.ShowWindow(hwnd, 3)
        else:
            user32.ShowWindow(hwnd, 3)
    elif action == "restore":
        if not behind:
            user32.ShowWindow(hwnd, 9)
    elif action == "close":
        user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE: the app may ask to save first
    elif action == "move":
        rect = w
        if not behind:
            user32.ShowWindow(hwnd, 9)
        user32.SetWindowPos(
            hwnd,
            None,
            rect["left"] if left is None else left,
            rect["top"] if top is None else top,
            rect["width"] if width is None else width,
            rect["height"] if height is None else height,
            0x0004 | 0x0010,  # SWP_NOZORDER | SWP_NOACTIVATE
        )
    else:
        raise DesktopError("action must be one of focus, minimize, maximize, restore, close, move")
    time.sleep(0.2)
    try:
        return {"action": action, "window": find_window(w["hwnd"])}
    except DesktopError:
        return {"action": action, "window": None, "note": "the window is gone"}


# --------------------------------------------------------- classic controls
#
# Win32, WinForms, VCL (Delphi), MFC and installer (Inno/NSIS) controls are real child windows.
# The managed UI Automation client sees many of them only as nameless "Pane"s, so they are read
# and driven here with the standard control messages, which also works while the window is in
# the background.

_REAL_TYPES = {
    "EDIT": "Edit",
    "RICHEDIT20W": "Edit",
    "RICHEDIT50W": "Edit",
    "COMBOBOX": "ComboBox",
    "LISTBOX": "List",
    "STATIC": "Text",
    "SYSLISTVIEW32": "List",
    "SYSTREEVIEW32": "Tree",
    "MSCTLS_TRACKBAR32": "Slider",
    "MSCTLS_PROGRESS32": "ProgressBar",
    "SYSTABCONTROL32": "Tab",
}


def _real_class(hwnd) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    user32.RealGetWindowClassW(hwnd, buffer, 256)  # the system class a control is built on
    return buffer.value


def _send_timeout(hwnd, message: int, wparam: int = 0, lparam=None) -> int | None:
    result = ctypes.c_size_t()
    ok = user32.SendMessageTimeoutW(hwnd, message, wparam, lparam, 0x0002, 3000, ctypes.byref(result))
    return result.value if ok else None  # SMTO_ABORTIFHUNG


def _control_text(hwnd) -> str | None:
    length = _send_timeout(hwnd, 0x000E)  # WM_GETTEXTLENGTH
    if length is None:
        return None
    if not length:
        return ""
    buffer = ctypes.create_unicode_buffer(min(length, 65535) + 1)
    if _send_timeout(hwnd, 0x000D, len(buffer), buffer) is None:  # WM_GETTEXT
        return None
    return buffer.value


if IS_WINDOWS:

    class VARIANT(ctypes.Structure):
        _fields_ = [("vt", ctypes.c_ushort), ("pad", ctypes.c_ushort * 3), ("value", ctypes.c_longlong),
                    ("extra", ctypes.c_void_p)]  # fmt: skip

    _IID_IACCESSIBLE = (ctypes.c_byte * 16).from_buffer_copy(
        uuid.UUID("618736e0-3c3d-11cf-810c-00aa00389b71").bytes_le
    )


def _msaa_role_state(hwnd) -> tuple[int, int] | None:
    """Role and state from the control's accessibility object (owner-drawn buttons, as WinForms
    and Delphi draw them, only tell there whether they are a checkbox and whether it is checked)."""
    ole32, oleacc = ctypes.windll.ole32, ctypes.windll.oleacc
    initialized = ole32.CoInitializeEx(None, 2) in (0, 1)
    pointer = ctypes.c_void_p()
    try:
        if oleacc.AccessibleObjectFromWindow(
            hwnd, ctypes.c_long(-4).value & 0xFFFFFFFF, ctypes.byref(_IID_IACCESSIBLE), ctypes.byref(pointer)
        ) or not pointer.value:  # fmt: skip
            return None
        table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        getter = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, VARIANT, ctypes.POINTER(VARIANT))
        values = []
        for slot in (13, 14):  # IAccessible::get_accRole, get_accState
            out = VARIANT()
            status = getter(table[slot])(pointer, VARIANT(vt=3), ctypes.byref(out))  # CHILDID_SELF
            values.append(out.value & 0xFFFFFFFF if status == 0 and out.vt == 3 else None)
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[2])(pointer)  # Release
        return (values[0], values[1]) if all(value is not None for value in values) else None
    except OSError:
        return None
    finally:
        if initialized:
            ole32.CoUninitialize()


def _control_type(hwnd) -> str | None:
    real = _real_class(hwnd).upper()
    if real == "BUTTON":
        kind = user32.GetWindowLongW(hwnd, -16) & 0x0F
        if kind == 0x0B:  # owner-drawn: ask its accessibility object what it is
            role = (_msaa_role_state(hwnd) or (0, 0))[0]
            return {0x2C: "CheckBox", 0x2D: "RadioButton"}.get(role, "Button")
        if kind in (2, 3, 5, 6):
            return "CheckBox"
        if kind in (4, 9):
            return "RadioButton"
        return "Group" if kind == 7 else "Button"
    return _REAL_TYPES.get(real)


def _toggle_state(hwnd) -> str | None:
    if user32.GetWindowLongW(hwnd, -16) & 0x0F == 0x0B:
        role_state = _msaa_role_state(hwnd)
        if role_state is None:
            return None
        state = role_state[1]
        return "On" if state & 0x10 else "Indeterminate" if state & 0x20 else "Off"
    return {0: "Off", 1: "On", 2: "Indeterminate"}.get(_send_timeout(hwnd, 0x00F0))  # BM_GETCHECK


def native_controls(top: int) -> list[dict]:
    """The visible classic controls inside a window, in tab order."""
    _require_windows()
    _dpi_aware()
    handles: list[int] = []
    user32.EnumChildWindows(wintypes.HWND(top), WNDENUMPROC(lambda h, _: handles.append(h) or True), 0)
    out = []
    for handle in handles:
        hwnd = wintypes.HWND(handle)
        if not user32.IsWindowVisible(hwnd):
            continue
        kind = _control_type(hwnd)
        if kind is None:
            continue
        r = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        control = {
            "hwnd": int(handle),
            "type": kind,
            "name": _title(hwnd) if kind != "Edit" else "",
            "class": _class(hwnd),
            "enabled": bool(user32.IsWindowEnabled(hwnd)),
            "rect": [r.left, r.top, r.right - r.left, r.bottom - r.top],
        }
        if kind in ("Edit", "ComboBox"):
            secret = kind == "Edit" and user32.GetWindowLongW(hwnd, -16) & 0x20  # ES_PASSWORD
            text = "(hidden)" if secret else _control_text(hwnd)
            control["value"] = text[:2000] if text is not None else None
        if kind in ("CheckBox", "RadioButton"):
            control["toggle"] = _toggle_state(hwnd)
        out.append(control)
    return out


def native_act(control: dict, verb: str, value: str | None = None) -> str | None:
    """Operate a classic control; None when this kind of control cannot do `verb` this way."""
    hwnd = wintypes.HWND(control["hwnd"])
    if not user32.IsWindow(hwnd):
        raise DesktopError("the control is gone")
    if not user32.IsWindowEnabled(hwnd):
        raise DesktopError(f"the control is disabled: {control.get('name') or control['type']}")
    kind = control["type"]
    if verb in ("invoke", "toggle", "select") and kind in ("Button", "CheckBox", "RadioButton"):
        # posted: a button that opens a modal dialog must not block this call
        user32.PostMessageW(hwnd, 0x00F5, 0, 0)  # BM_CLICK
        time.sleep(0.15)
        return {"Button": "invoked", "CheckBox": "toggled", "RadioButton": "selected"}[kind]
    if verb == "set_value" and kind in ("Edit", "ComboBox"):
        if _send_timeout(hwnd, 0x000C, 0, ctypes.c_wchar_p(value or "")) is None:  # WM_SETTEXT
            raise DesktopError("the window did not respond")
        return "value set"
    return None


# ------------------------------------------------------------- screenshots

_last_shot: dict | None = None  # origin + scale of the latest screenshot, for input coordinates
_window_scale: dict[int, float] = {}  # scale of the latest screenshot of each window, for input(window=)
_lock = threading.Lock()
PEEK_S = 0.4  # a minimized window shown again needs a moment to draw itself
PEEK_NOTE = "the window was minimized: it was shown without taking the focus for this picture, then put back"
CAPTURE_OCCLUDED = (
    "CAPTURE_OCCLUDED: Windows gave no picture of this window itself (PrintWindow failed or drew only "
    "black: GPU-drawn or protected content). The screen in its place was not used instead, since "
    "another window may cover it. Its controls can still be read: ui(window, action='inspect')."
)


def require_capture(w: dict, what: str = "截图") -> None:
    """A password manager's window is shown to the model (picture or control text) only within the
    10 minutes the person at the machine allowed; otherwise they are asked first. `what` names it in
    that dialog (a control action asked for "截图" until the second review of 2026-12-12)."""
    from . import approvals

    if (w.get("process") or "").lower() not in approvals.PROTECTED_EXES:
        return
    app = app_of(w["hwnd"])
    try:
        approvals.check(app, what, before=_before_asking(app, what))
    except approvals.NotOperable as exc:
        raise approvals.NotOperable("这是密码管理器，要用请让电脑前的人放开一次。 " + str(exc)) from exc


def _mask_protected(image, left: int, top: int) -> list[str]:
    from . import approvals

    masked: list[str] = []
    for w in windows():
        exe = w["process"].lower()
        if exe not in approvals.PROTECTED_EXES or w["minimized"] or approvals.status(exe) == "session":
            continue
        x1, y1 = max(0, w["left"] - left), max(0, w["top"] - top)
        x2 = min(image.size[0], w["left"] + w["width"] - left)
        y2 = min(image.size[1], w["top"] + w["height"] - top)
        if x1 < x2 and y1 < y2:
            image.paste("black", (x1, y1, x2, y2))
            app = app_of(w["hwnd"])
            name = app.name or app.exe
            if name not in masked:
                masked.append(name)
    return masked


@contextlib.contextmanager
def peek(window):
    """While capturing a minimized window: show it without activating it, then put it back exactly
    as it was (minimized, and maximized again when it is restored). Screenshots of minimized
    windows failed 11 times in the 2026-11-01 review, and restoring them first needed an approval."""
    if window is None or not IS_WINDOWS:
        yield None
        return
    w = find_window(window)
    require_capture(w)
    if not w.get("minimized"):
        yield None
        return
    hwnd = wintypes.HWND(w["hwnd"])
    placement = WINDOWPLACEMENT()
    placement.length = ctypes.sizeof(WINDOWPLACEMENT)
    saved = bool(user32.GetWindowPlacement(hwnd, ctypes.byref(placement)))
    user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE: its normal size, the focus stays where it is
    time.sleep(PEEK_S)
    try:
        yield PEEK_NOTE
    finally:
        if saved:
            placement.showCmd = 7  # SW_SHOWMINNOACTIVE, with the flags it had (restore to maximized)
            user32.SetWindowPlacement(hwnd, ctypes.byref(placement))
        else:
            user32.ShowWindow(hwnd, 7)


def _print_window(hwnd, width: int, height: int):
    from PIL import Image

    screen_dc = user32.GetDC(None)
    memory_dc = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = gdi32.CreateCompatibleBitmap(screen_dc, width, height)
    old = gdi32.SelectObject(memory_dc, bitmap)
    try:
        if not user32.PrintWindow(hwnd, memory_dc, 2):  # PW_RENDERFULLCONTENT
            return None
        header = (ctypes.c_uint32 * 10)(40, width, (-height) & 0xFFFFFFFF, 1 | (32 << 16), 0, 0, 0, 0, 0, 0)
        buffer = ctypes.create_string_buffer(width * height * 4)
        if not gdi32.GetDIBits(memory_dc, bitmap, 0, height, buffer, header, 0):
            return None
        return Image.frombuffer("RGB", (width, height), buffer, "raw", "BGRX", 0, 1)
    finally:
        gdi32.SelectObject(memory_dc, old)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(None, screen_dc)


def _content_scale(hwnd) -> float:
    """How much Windows enlarges this window's own drawing on its monitor. Above 1 for programs that
    do not follow the monitor's DPI themselves: their PrintWindow picture is that much smaller."""
    try:
        context = user32.GetWindowDpiAwarenessContext(hwnd)
        awareness = user32.GetAwarenessFromDpiAwarenessContext(context)
        if awareness not in (0, 1):  # per-monitor aware, or unknown
            return 1.0
        try:
            program_dpi = user32.GetDpiFromDpiAwarenessContext(context)
        except AttributeError:  # before Windows 10 1803
            program_dpi = 0
        if not program_dpi:
            program_dpi = 96 if awareness == 0 else user32.GetDpiForSystem()
        x, y = wintypes.UINT(), wintypes.UINT()
        monitor = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if shcore is None or shcore.GetDpiForMonitor(monitor, 0, ctypes.byref(x), ctypes.byref(y)) != 0:
            return 1.0  # MDT_EFFECTIVE_DPI
        return x.value / program_dpi if program_dpi else 1.0
    except (AttributeError, OSError):
        return 1.0


def _fit_drawing(image, scale: float):
    """A DPI-unaware program draws at its own (smaller) size into the top-left corner of the
    PrintWindow picture; enlarge that part to the window's size on screen, as Windows shows it."""
    if scale <= 1.01:
        return image
    from PIL import Image

    width, height = image.size
    drawn = (max(1, round(width / scale)), max(1, round(height / scale)))
    beside = image.crop((min(drawn[0] + 1, width), 0, width, height)).getbbox()
    below = image.crop((0, min(drawn[1] + 1, height), width, height)).getbbox()
    if beside or below:  # the program drew the whole window itself (GDI scaling): keep it
        return image
    return image.crop((0, 0, *drawn)).resize((width, height), Image.Resampling.BICUBIC)


if IS_WINDOWS:
    try:
        user32.GetWindowDpiAwarenessContext.argtypes = [wintypes.HWND]
        user32.GetWindowDpiAwarenessContext.restype = ctypes.c_void_p
        user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
        user32.GetDpiFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.GetDpiFromDpiAwarenessContext.restype = wintypes.UINT
    except AttributeError:
        pass


def capture(
    window: str | int | None = None, monitor: int | None = None, region: list[int] | None = None
) -> tuple[object, dict]:
    """The full-resolution picture of a window (even when covered by others), a monitor, a region
    [left, top, width, height] or the whole desktop, and where it sits on the screen:
    {'left', 'top', 'target', 'key', 'note'?}. A window's picture is only ever its own drawing:
    when Windows gives none, CAPTURE_OCCLUDED, never the screen in its place (Epic 004 ticket 3)."""
    from . import secret_store

    if secret_store.shown():  # masking covers text, not pictures
        raise DesktopError(
            "The person is looking at a stored secret in WinHand's window: no screenshots until they "
            f"hide it (at most {secret_store.SHOWN_FOR_S:.0f} s). Try again in a moment."
        )
    _require_windows()
    _dpi_aware()
    from PIL import ImageGrab

    state = desktop_state()
    target: dict = {}
    image = None
    if window is not None:
        w = find_window(window)
        require_capture(w)
        if w["minimized"]:
            raise DesktopError("the window is minimized; restore it first (window action=restore)")
        target = {"window": {k: w[k] for k in ("hwnd", "title", "process")}}
        key: tuple = ("window", w["hwnd"])
        left, top, width, height = w["left"], w["top"], w["width"], w["height"]
        full = RECT()
        hwnd = wintypes.HWND(w["hwnd"])
        user32.GetWindowRect(hwnd, ctypes.byref(full))
        image = _print_window(hwnd, full.right - full.left, full.bottom - full.top)
        if image is not None:
            image = _fit_drawing(image, _content_scale(hwnd))
            # trim the invisible resize border so the picture matches the visible frame
            image = image.crop(
                (left - full.left, top - full.top, left - full.left + width, top - full.top + height)
            )
            if not image.getbbox():  # all black: GPU-drawn content PrintWindow cannot copy
                image = None
        if state != "ok":
            if image is None:
                raise DesktopUnavailable(state)
            target["note"] = DESKTOP_MESSAGES[state] + " This picture is the window's own drawing."
        if image is None:
            # the screen in that place could show another window over it: the person's, perhaps
            raise DesktopError(CAPTURE_OCCLUDED)
    else:
        if state != "ok":
            raise DesktopUnavailable(state)
        if region is not None:
            if len(region) != 4:
                raise DesktopError("region is [left, top, width, height] in screen pixels")
            left, top, width, height = region
            key = ("region", tuple(region))
        elif monitor is not None:
            screens = monitors()
            if not 0 <= monitor < len(screens):
                raise DesktopError(f"monitor must be 0..{len(screens) - 1}")
            m = screens[monitor]
            left, top, width, height = m["left"], m["top"], m["width"], m["height"]
            target = {"monitor": monitor}
            key = ("monitor", monitor)
        else:
            left, top, width, height = _virtual_screen()
            target = {"desktop": True}
            key = ("desktop",)
    if image is None:
        image = ImageGrab.grab(bbox=(left, top, left + width, top + height), all_screens=True)
    masked = _mask_protected(image, left, top)
    if masked:
        target["masked"] = masked
    note = target.pop("note", None)
    place = {"left": left, "top": top, "target": target, "key": key}
    if note:
        place["note"] = note
    return image, place


# ------------------------------------------------------------ waiting for the picture

_seen: dict[tuple, tuple[float, object]] = {}  # target -> (time, greyscale picture) of its latest screenshot
SEEN_FOR_S = 600


def _grey(image):
    return image.convert("L")


def changed_box(before, after) -> tuple[int, int, int, int] | None:
    """The outline of the pixels that differ by more than 16 grey levels (None: the same picture);
    a different size counts as a change of everything."""
    if before.size != after.size:
        return (0, 0, *after.size)
    from PIL import ImageChops

    return ImageChops.difference(before, after).point(lambda v: 255 if v > 16 else 0).getbbox()


def small_change(box, zoom: float = 1.0) -> bool:
    """A change that fits a text cursor or a blinking icon (up to 32 x 48 pixels at 100 % scaling,
    `zoom` times that on a scaled screen; any height when at most 8 pixels wide, as the cursor of a
    large font): such a change only counts once it has lasted, or never comes back to an earlier
    picture."""
    width, height = box[2] - box[0], box[3] - box[1]
    return width <= 8 * zoom or (width <= 32 * zoom and height <= 48 * zoom)


def _zoom() -> float:
    """The screen scaling (1.0 = 100 %), for sizes measured in pixels."""
    try:
        return max(1.0, user32.GetDpiForSystem() / 96) if IS_WINDOWS else 1.0
    except (AttributeError, OSError):
        return 1.0


def _remember(key: tuple, grey) -> None:
    now = time.monotonic()
    with _lock:
        for old in [k for k, (when, _) in _seen.items() if now - when > SEEN_FOR_S]:
            del _seen[old]
        if len(_seen) >= 8 and key not in _seen:
            del _seen[min(_seen, key=lambda k: _seen[k][0])]
        _seen[key] = (now, grey)


def _previous(key: tuple):
    with _lock:
        found = _seen.get(key)
    return found[1] if found and time.monotonic() - found[0] <= SEEN_FOR_S else None


WAIT_PICTURE_S = 0.25


LASTING_S = 2.0  # a small change counts once it lasted this long: longer than the slowest cursor blink
FORGIVE_S = 2.0  # at most one one-off large picture is overlooked in this time ('stable')


def _foreground_box(place: dict, size: tuple[int, int]):
    """(crop box in the picture, title) of the window in front, or None."""
    if not IS_WINDOWS:
        return None
    hwnd = user32.GetForegroundWindow()
    rect = RECT()
    if not hwnd or not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    left, top = max(0, rect.left - place["left"]), max(0, rect.top - place["top"])
    right, bottom = min(size[0], rect.right - place["left"]), min(size[1], rect.bottom - place["top"])
    if right - left < 16 or bottom - top < 16:
        return None
    return (left, top, right, bottom), _title(hwnd)


def _changed_area(box, place: dict, judge) -> dict:
    """A changed area of a wait's picture in screen pixels, and the window that shows it."""
    dx, dy = (judge[0][0], judge[0][1]) if judge else (0, 0)
    left, top = place["left"] + dx + box[0], place["top"] + dy + box[1]
    out = {"rect": [left, top, box[2] - box[0], box[3] - box[1]]}
    if IS_WINDOWS:
        with contextlib.suppress(Exception):
            out["window"] = _title(
                root_window_at(left + (box[2] - box[0]) // 2, top + (box[3] - box[1]) // 2)
            )
    return out


def wait_picture(window, monitor, region, condition: str, timeout_s: float, stable_ms: float):
    """Capture until the picture differs from this target's previous screenshot ('change') or has
    not changed for stable_ms ('stable'). Returns (image, place, facts).

    Changes are measured against a reference picture, not the capture before, so slow changes (a
    progress bar, a fade) add up. A window drawing itself now and then delivers one half-painted
    picture, and cursors blink: for 'change' a large change must show on two captures in a row and a
    small one must last a few seconds; for 'stable' a small picture coming back to one seen lately is
    no change, nor is (once in a while) a large one that lasted a single capture."""
    if condition not in ("change", "stable"):
        raise DesktopError("wait is change or stable")
    began = time.monotonic()
    deadline = began + max(0.0, min(timeout_s, 40))
    still_for = max(200, min(stable_ms, 10_000)) / 1000
    image, place = capture(window, monitor, region)
    # the whole desktop never settles while a video plays somewhere (four waits of 20-30 s in the
    # 2026-11-01 review): without a target, 'stable' looks at the window in front only
    judge = (
        _foreground_box(place, image.size)
        if condition == "stable" and window is None and monitor is None and region is None
        else None
    )

    def view(picture):
        return _grey(picture.crop(judge[0]) if judge else picture)

    grey = view(image)
    moving = None  # 'stable': where the latest change was seen, in screen pixels
    reference = _previous(place["key"]) if condition == "change" else None
    if reference is None:
        reference = grey
    last_change = began
    changed_since = None  # 'change': when the difference seen now first appeared
    large_before = False  # 'change': the capture before differed largely too
    states = [grey]  # 'stable': small pictures seen lately (a cursor on and off): coming back is no change
    suspect = None  # 'stable': (reference, last_change, states) before a large change that may be one-off
    forgiven = -FORGIVE_S
    large_at = -FORGIVE_S  # 'stable': when the latest large change was seen
    large_prior = -FORGIVE_S  # 'stable': the large change before that one
    zoom = _zoom()

    def facts(matched: bool) -> dict:
        out = {"condition": condition, "matched": matched, "waited_s": round(time.monotonic() - began, 1)}
        if judge:
            out["judged_on"] = f"the window in front, {judge[1]!r} (pass window= to wait on another one)"
        if not matched:
            out["note"] = (
                "the picture did not change in time" if condition == "change" else "the picture kept changing"
            ) + "; this is how it looks now (call again to keep waiting)"
            if moving:
                out["kept_changing"] = moving
        return out

    while True:
        now = time.monotonic()
        box = changed_box(reference, grey)
        if condition == "change":
            if box is None:
                changed_since, large_before = None, False
            else:
                large = not small_change(box, zoom)
                if large and large_before:
                    return image, place, facts(True)  # a large change, still there on the next capture
                large_before = large
                changed_since = changed_since or now
                if now - changed_since >= LASTING_S:
                    return image, place, facts(True)
        if condition == "stable" and suspect is not None:
            before, earlier, kept = suspect
            suspect = None
            lone = large_at - large_prior >= FORGIVE_S  # no other large change just before it
            if changed_box(before, grey) is None and lone and now - forgiven >= FORGIVE_S:
                # the large change lasted one capture: a half-painted picture, not a change
                reference, last_change, states, forgiven = grey, earlier, kept, now
                box = None
        if condition == "stable" and box is not None:
            moving = _changed_area(box, place, judge)
            if small_change(box, zoom):
                if not any(changed_box(state, grey) is None for state in states):
                    states = [*states[-3:], grey]  # a new small picture, not a cursor blinking back
                    last_change = now
            else:
                suspect = (reference, last_change, states)
                states, last_change = [grey], now
                large_prior, large_at = large_at, now
            reference = grey
        if condition == "stable" and time.monotonic() - last_change >= still_for:
            return image, place, facts(True)
        if time.monotonic() >= deadline:
            return image, place, facts(False)
        time.sleep(WAIT_PICTURE_S)
        image, place = capture(window, monitor, region)
        grey = view(image)


def screenshot(
    window: str | int | None = None,
    monitor: int | None = None,
    region: list[int] | None = None,
    max_side: int = media.MAX_SIDE,
    wait: str | None = None,
    timeout_s: float = 20,
    stable_ms: float = 1000,
    save_to: str | None = None,
) -> tuple[bytes, str, dict]:
    """Capture the whole desktop, one monitor, a region [left, top, width, height] or a window
    (even when covered by others, or minimized), optionally once it changed or settled (wait).
    Returns the encoded image and how its pixels map to the screen. save_to: the full-resolution
    picture also goes to that file (PNG, or JPEG for .jpg/.jpeg)."""
    global _last_shot
    waited = None
    with peek(window) as peeked:
        if wait:
            image, place, waited = wait_picture(window, monitor, region, wait, timeout_s, stable_ms)
        else:
            image, place = capture(window, monitor, region)
    if peeked:
        place["note"] = " ".join(p for p in (place.get("note"), peeked) if p)
    _remember(place["key"], _grey(image))
    left, top = place["left"], place["top"]
    data, fmt, facts = media.encode_image(image, max_side)
    saved = _keep_original(image)
    if saved:
        facts["original_file"] = saved
    facts.update(place["target"])
    facts.update({"screen_left": left, "screen_top": top})
    if place.get("note"):
        facts["note"] = place["note"]
    if waited:
        facts["wait"] = waited
    with _lock:
        _last_shot = {"left": left, "top": top, "scale": facts["scale"]}
        if place["key"][0] == "window":
            _window_scale.pop(place["key"][1], None)
            _window_scale[place["key"][1]] = facts["scale"]
            while len(_window_scale) > 32:
                del _window_scale[next(iter(_window_scale))]
    if save_to:
        facts["saved"] = _save_picture(image, save_to)
    facts["coordinates"] = (
        "input(x, y) uses this image's pixels; they map to the screen as "
        f"screen = ({left}, {top}) + pixel / {facts['scale']}"
    )
    return data, fmt, facts


SHOTS_KEPT = 30


def _save_picture(image, path: str) -> str:
    """The full-resolution capture written to `path` (absolute): JPEG for .jpg/.jpeg, else PNG."""
    from . import winenv

    target = os.path.expandvars(os.path.expanduser(path))
    if not os.path.isabs(target):
        raise DesktopError(f"give an absolute path to save the screenshot to, not {path!r}")
    full = winenv.long_path(target)
    os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
    if target.lower().endswith((".jpg", ".jpeg")):
        image.convert("RGB").save(full, "JPEG", quality=90)
    else:
        image.save(full, "PNG", compress_level=1)
    return target


def _keep_original(image) -> str | None:
    """Save the full-resolution capture (the returned image may be scaled down) so details can
    be read later with fs_read on a region or handed over with fs_send. Keeps the latest few."""
    from .config import home

    try:
        folder = home() / "shots"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"shot-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.png"
        image.save(path, "PNG", compress_level=1)
        for old in sorted(folder.glob("shot-*.png"))[:-SHOTS_KEPT]:
            old.unlink(missing_ok=True)
        return str(path)
    except OSError:
        return None


def to_screen(x: float, y: float, space: str = "screenshot") -> tuple[int, int]:
    if space == "screen":
        return round(x), round(y)
    with _lock:
        shot = _last_shot
    if shot is None:
        raise DesktopError("no screenshot yet: take one first, or pass coordinates='screen'")
    return round(shot["left"] + x / shot["scale"]), round(shot["top"] + y / shot["scale"])


# ------------------------------------------------------------------- input

if IS_WINDOWS:

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]


def _send(*events) -> None:
    from . import presence

    array = (INPUT * len(events))(*events)
    sent = user32.SendInput(len(events), array, ctypes.sizeof(INPUT))
    if sent:
        presence.note_sent()  # the input seen next is winhand's own, not the person's
    if sent != len(events):
        raise DesktopError(
            "Windows blocked the input: the screen may be locked, a UAC prompt may be showing, "
            "or the target window runs as administrator"
        )


def _mouse(flags: int, x: int = 0, y: int = 0, data: int = 0):
    event = INPUT(type=0)
    event.u.mi = MOUSEINPUT(x, y, data & 0xFFFFFFFF, flags, 0, 0)
    return event


def _move_event(x: int, y: int):
    vx, vy, vw, vh = _virtual_screen()
    nx = round((x - vx) * 65535 / max(vw - 1, 1))
    ny = round((y - vy) * 65535 / max(vh - 1, 1))
    return _mouse(0x0001 | 0x8000 | 0x4000, nx, ny)  # MOVE | ABSOLUTE | VIRTUALDESK


_BUTTONS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}

_VK = {
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "cmd": 0x5B,
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "space": 0x20,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "capslock": 0x14, "printscreen": 0x2C, "menu": 0x5D, "apps": 0x5D,
    "volumeup": 0xAF, "volumedown": 0xAE, "mute": 0xAD, "playpause": 0xB3,
}  # fmt: skip
_EXTENDED = {0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x26, 0x28, 0x25, 0x27, 0x5B, 0x5D}


def _vk(name: str) -> int:
    key = name.strip().lower()
    if key in _VK:
        return _VK[key]
    if len(key) >= 2 and key[0] == "f" and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        return 0x70 + int(key[1:]) - 1
    if len(key) == 1 and key.isalnum():
        return ord(key.upper())
    punctuation = {";": 0xBA, "=": 0xBB, ",": 0xBC, "-": 0xBD, ".": 0xBE, "/": 0xBF, "`": 0xC0,
                   "[": 0xDB, "\\": 0xDC, "]": 0xDD, "'": 0xDE}  # fmt: skip
    if key in punctuation:
        return punctuation[key]
    raise DesktopError(f"unknown key {name!r} (examples: ctrl+c, alt+tab, win+r, enter, f5, pagedown)")


def _key(vk: int, up: bool = False):
    event = INPUT(type=1)
    event.u.ki = KEYBDINPUT(vk, 0, (0x0002 if up else 0) | (0x0001 if vk in _EXTENDED else 0), 0, 0)
    return event


def press(combo: str) -> None:
    """'ctrl+shift+esc', 'alt+f4', 'enter' ..."""
    codes = [_vk(part) for part in combo.split("+") if part.strip()]
    if not codes:
        raise DesktopError("empty key combination")
    _send(*[_key(c) for c in codes], *[_key(c, up=True) for c in reversed(codes)])


def type_text(text: str) -> None:
    """Type any text (Chinese included) as Unicode keystrokes, independent of the keyboard layout."""
    events = []
    for char in text:
        if char == "\n":
            events += [_key(0x0D), _key(0x0D, up=True)]
            continue
        if char == "\r":
            continue
        units = char.encode("utf-16-le")
        for i in range(0, len(units), 2):
            code = int.from_bytes(units[i : i + 2], "little")
            down = INPUT(type=1)
            down.u.ki = KEYBDINPUT(0, code, 0x0004, 0, 0)  # KEYEVENTF_UNICODE
            up = INPUT(type=1)
            up.u.ki = KEYBDINPUT(0, code, 0x0004 | 0x0002, 0, 0)
            events += [down, up]
    for start in range(0, len(events), 200):  # keep bursts small so apps keep up
        _send(*events[start : start + 200])
        time.sleep(0.01)


def _uses_windows_key(keys: str) -> bool:
    return any(_VK.get(part.strip().lower()) == 0x5B for combo in keys.split() for part in combo.split("+"))


_MOUSE_WORDS = {
    "click": "点击", "double_click": "双击", "triple_click": "三击", "right_click": "右键点击",
    "mouse_down": "按下鼠标", "mouse_up": "松开鼠标", "drag": "拖动", "scroll": "滚动", "hscroll": "横向滚动",
}  # fmt: skip
_MODIFIERS = {"ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "cmd": 0x5B}
HOLD_MAX_S = 10.0
REPEAT_MAX = 50


def _modifier_names(held) -> str:
    return "+".join(k for k, v in _MODIFIERS.items() if v in held and k not in ("control", "cmd"))


def modifier_codes(modifiers) -> list[int]:
    """'ctrl+shift' or ['ctrl', 'shift'] as virtual-key codes, each once."""
    if not modifiers:
        return []
    items = [modifiers] if isinstance(modifiers, str) else list(modifiers)
    codes = []
    for part in (p.strip().lower() for item in items for p in str(item).split("+")):
        if not part:
            continue
        if part not in _MODIFIERS:
            raise DesktopError(f"modifiers are ctrl, shift, alt and win, not {part!r}")
        codes.append(_MODIFIERS[part])
    return list(dict.fromkeys(codes))


def cursor_position() -> dict:
    """Where the mouse pointer is: on the screen, and in the latest screenshot's pixels."""
    _require_windows()
    _dpi_aware()
    here = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(here)):
        raise DesktopError("cannot tell where the mouse pointer is right now")
    out: dict = {"action": "cursor_position", "screen": [here.x, here.y]}
    with _lock:
        shot = _last_shot
    if shot is not None:
        out["screenshot"] = [
            round((here.x - shot["left"]) * shot["scale"]),
            round((here.y - shot["top"]) * shot["scale"]),
        ]
    return out


def in_window(window, x: float, y: float) -> tuple[int, int]:
    """Pixels of a window (0, 0 = its top-left corner, as in a screenshot of it) on the screen: with
    the scale of the latest screenshot of that window, else 1:1."""
    w = find_window(window)
    with _lock:
        scale = _window_scale.get(w["hwnd"], 1.0)
    return round(w["left"] + x / scale), round(w["top"] + y / scale)


def _aims(
    action: str,
    point: tuple[int, int] | None,
    end: tuple[int, int] | None,
    keys: str | None = None,
    text: str | None = None,
    held=(),
) -> list[tuple]:
    """Where an input action goes, each with the words that name it to the person: ("at", x, y,
    words) the window under that point for mouse buttons and wheels, ("foreground", words) the one
    in front for keys, ("shell", words) the shell for Windows-key combinations. held: the
    modifiers held during a mouse action (virtual-key codes)."""
    typed = f"输入文字（{len(text or '')} 个字）"
    if action == "type" and point is not None:  # type clicks there first: the text goes to that window
        return [("at", *point, f"点击 {point} 后{typed}")]
    aims: list[tuple] = []
    if action in ("keys", "hold_key") and keys and _uses_windows_key(keys):
        # also held down (only pressed, until the fourth review of 2026-12-12)
        aims.append(("shell", f"按键 {keys}" if action == "keys" else f"按住 {keys}"))
    if action in ("type", "keys"):  # keys go to the foreground window, wherever x, y point
        return [*aims, ("foreground", f"按键 {keys}" if action == "keys" else typed)]
    if action == "hold_key":
        return [*aims, ("foreground", f"按住 {keys}")]
    if action not in _MOUSE_WORDS:
        return []
    if point is None:
        here = wintypes.POINT()
        if not user32.GetCursorPos(ctypes.byref(here)):
            raise DesktopError("cannot tell where the mouse pointer is; nothing was sent (give x and y)")
        point = (here.x, here.y)
    word = _MOUSE_WORDS[action]
    aims.append(("at", *point, f"{word} {point}"))
    if end is not None:
        aims.append(("at", *end, f"{word}到 {end}"))
    if held:
        # Modifiers held for a click are keys: they go to the window in front, the Windows key to
        # the shell as well, and that need not be the window under the point. After the points: the
        # first aim stays the window the mouse goes to. (They were sent with only the window at the
        # point looked at, until the fifth review of 2026-12-12.)
        with_keys = f"{word}时按住 {_modifier_names(held)}"
        if 0x5B in held:
            aims.append(("shell", with_keys))
        aims.append(("foreground", with_keys))
    return aims


def _check_target(
    action: str,
    point: tuple[int, int] | None,
    end: tuple[int, int] | None,
    keys: str | None = None,
    text: str | None = None,
    held=(),
) -> list[int]:
    """Refuse input to a window that may not be operated (require_operable), asking the person
    where they have not allowed its program yet: the one under the pointer for mouse buttons and
    wheels, the foreground one for keys, the shell for Windows-key combinations. Returns the windows
    it looked at: the caller compares them with the ones the input would go to when it is sent
    (_receivers)."""
    checked = []
    for kind, *where, what in _aims(action, point, end, keys, text, held):
        if kind == "at":
            checked.append(check_window_at(*where, what))
        elif kind == "shell":
            checked.append(check_shell(what))
        else:
            checked.append(check_foreground(what))
    return checked


def _receivers(action, point, end, keys=None, text=None, held=()) -> list[int]:
    """The windows the input would go to right now, in the order of _check_target, nobody asked."""
    found = []
    for kind, *where, _ in _aims(action, point, end, keys, text, held):
        if kind == "at":
            found.append(window_at(*where))
        elif kind == "shell":
            found.append(_taskbar())
        else:
            found.append(window_in_front())
    return found


def _of_window(hwnd: int, top: int) -> bool:
    """Whether top-level window hwnd is `top`, a window it owns (its dialog, also a dialog of that
    one), or one of its menus and popups (menus_of): where input named for `top` may land."""
    return bool(hwnd) and (hwnd == top or _owns(top, hwnd) or hwnd in menus_of(top))


LAST_LOOKS = 3  # times an input action looks at where it goes before it gives up


def _last_looks(action, point, end, keys, text, so_far: str, held=()) -> list[int]:
    """The windows the input goes to, each one allowed (_check_target asks the person where it is
    not yet), and still the ones it goes to once the stop keys and the person were looked at again.
    Asking them can take as long as they take to answer (40 s), waiting for them to leave the
    keyboard the rest of the action's 2 s: neither may be the last thing before the input goes out.
    So after both, where the input goes is looked at once more, without waiting, and when that is
    another window by now it starts over. (Until the second review of 2026-12-12 the stop keys
    pressed while they were asked did not hold the input back; until the third, the wait for them
    came after the windows were checked, and keys went to whatever window came to the front during
    it.)"""
    from . import presence

    for _ in range(LAST_LOOKS):
        checked = _check_target(action, point, end, keys, text, held)
        presence.again(f"input {action}", so_far=so_far)
        if _receivers(action, point, end, keys, text, held) == checked:
            return checked
    raise DesktopError(
        f"the window the input would go to changed {LAST_LOOKS} times while it was checked; "
        f"{so_far}. Take a new look (screenshot, window list), then try again"
    )


def _to_the_front_window(action: str, point) -> bool:
    """Whether the input is keys or text, which go to the window in front wherever x and y point;
    text typed at a point follows a click there and is judged when that click is out."""
    return action in ("keys", "hold_key") or (action == "type" and point is None)


def _refuse_elsewhere(action, point, checked: list[int], target: dict | None, expect, so_far: str) -> None:
    """Nothing is sent when the input would go to another window than the one the caller named:
    with window= (it gave that one's pixels, or types into it) or with expect (the top-level window
    it found the point in: a control of it, text read in it). Judged by the kind of input. By
    whether x and y came with it until the fourth review of 2026-12-12: keys given with a point
    went by what lay at the point, not by the window in front, which they go to; a click without
    one, which lands where the pointer is, went by nothing at all; and the pointer was moved to
    text another window had come to lie on."""
    if _to_the_front_window(action, point):
        if target is not None and not in_front(target["hwnd"]):
            # in front when it was brought there; another one may have come forward since
            # (unchecked until the third review)
            raise DesktopError(
                "another window came to the front before the keys went out, and they go to the "
                f"window in front; {so_far}. Take a new look (screenshot, window list), then try again"
            )
        return
    if expect is not None:
        mine = point is None or belongs_at(*point, expect)
    elif target is not None and action not in ("move", "mouse_up"):
        # The window that was checked: under the point, or under the pointer when no x and y were
        # given. Any window there went until the third review. Not for letting a button go: one
        # that is down comes up wherever a drag ends
        mine = bool(checked) and _of_window(checked[0], target["hwnd"])
    else:
        return
    if not mine:
        where = f"at ({point[0]}, {point[1]})" if point is not None else "under the mouse pointer"
        raise DesktopError(
            f"another window is {where} now, where the input was to go; {so_far}. Take a new look "
            "(screenshot, ui inspect), then try again; if the window there is the one you mean, "
            "name that one or give screen coordinates"
        )


_INPUT_ACTIONS = (
    "click", "double_click", "triple_click", "right_click", "move", "drag", "scroll", "hscroll", "mouse_down",
    "mouse_up", "type", "keys", "hold_key", "cursor_position",
)  # fmt: skip


def _check_arguments(action, point, drag_end, button, text, keys) -> None:
    """Wrong arguments fail before anyone is asked to approve the action."""
    if action not in _INPUT_ACTIONS:
        raise DesktopError("action is one of " + ", ".join(_INPUT_ACTIONS))
    if (
        action in ("click", "double_click", "triple_click", "move", "mouse_down", "mouse_up")
        and button not in _BUTTONS
    ):
        raise DesktopError("button is left, right or middle")
    if action == "move" and point is None:
        raise DesktopError("give x and y")
    if action == "drag" and (point is None or drag_end is None):
        raise DesktopError("drag needs x, y, to_x, to_y")
    if action == "type" and not text:
        raise DesktopError("type needs text")
    if action == "hold_key":
        if not keys or len(keys.split()) != 1:
            raise DesktopError("hold_key needs one key or combination, e.g. keys='shift' or keys='w'")
    if action in ("keys", "hold_key"):
        if not keys or not keys.split():
            raise DesktopError("keys needs a combination such as ctrl+s or a sequence like 'tab tab enter'")
        for combo in keys.split():
            if not [_vk(part) for part in combo.split("+") if part.strip()]:  # unknown keys raise here
                raise DesktopError("empty key combination")


def input_action(
    action: str,
    x: float | None = None,
    y: float | None = None,
    to_x: float | None = None,
    to_y: float | None = None,
    button: str = "left",
    text: str | None = None,
    keys: str | None = None,
    amount: int = 3,
    coordinates: str = "screenshot",
    modifiers=None,
    duration_s: float = 1.0,
    repeat: int = 1,
    window=None,
    expect: int | None = None,
) -> dict:
    """modifiers are held during a mouse action (ctrl+click, shift+scroll); hold_key holds `keys`
    for duration_s; repeat presses a keys sequence again; window: x/y are pixels of that window
    (as in a screenshot of it), and it is brought to the front first; expect: the top-level window
    the point was found in (a control of it, text read in it): nothing is sent when another window
    is there by the time the input goes out."""
    _require_windows()
    _dpi_aware()
    if action == "cursor_position":
        return cursor_position()
    require_desktop()  # locked, a UAC prompt, disconnected: Windows would drop the input
    held = modifier_codes(modifiers)
    if held and action in ("type", "keys", "hold_key", "move"):
        raise DesktopError("modifiers go with mouse actions; for keys write them in: keys='ctrl+shift+t'")
    if not 1 <= int(repeat) <= REPEAT_MAX:
        raise DesktopError(f"repeat is 1 to {REPEAT_MAX}")
    done: dict = {"action": action}
    target = None
    if window is not None:
        target = find_window(window)
        done["window"] = target["title"]

    def place(px, py):
        return in_window(target["hwnd"], px, py) if target is not None else to_screen(px, py, coordinates)

    point = None
    if x is not None and y is not None:
        point = place(x, y)
        done["screen"] = list(point)
    drag_end = None
    if action == "drag" and point and to_x is not None and to_y is not None:
        drag_end = place(to_x, to_y)
    _check_arguments(action, point, drag_end, button, text, keys)
    from . import presence

    with presence.acting(f"input {action}") as said:  # waits while the person uses the machine
        so_far = "nothing was sent"
        if target is not None and action != "move":
            require_operable(target["hwnd"], f"{_MOUSE_WORDS.get(action, '键盘输入')}（窗口内）")
            if user32.GetForegroundWindow() != target["hwnd"]:
                presence.again(f"input {action}", so_far=so_far)  # they were asked: a while ago by now
                focused = _force_foreground(wintypes.HWND(target["hwnd"]))
                if focused:
                    so_far = "the window was brought to the front, nothing was sent"
                if point is not None:  # it moved or was restored on the way to the front
                    point = place(x, y)
                    done["screen"] = list(point)
                    if drag_end is not None:
                        drag_end = place(to_x, to_y)
                # a click lands where the window shows (topmost, or simply uncovered) even when Windows
                # keeps another one in front; keys and text need it in front
                shows = point is not None and root_window_at(*point) == target["hwnd"]
                if not focused and (_to_the_front_window(action, point) or not shows):
                    raise DesktopError("Windows refused to bring the window forward; nothing was sent")
        checked = _last_looks(action, point, drag_end, keys, text, so_far, held)
        _refuse_elsewhere(action, point, checked, target, expect, so_far)
        done.update(said)
        if held:
            _send(*[_key(c) for c in held])
            done["modifiers"] = _modifier_names(held)
        try:
            if action == "type" and point is not None:
                # The click can bring another window to the front (a link, a launcher, a dialog of
                # another program), and the text goes to the window in front: looked at like text
                # typed without a point, the person asked where that program is not allowed yet.
                # (Typed 100 ms after the click, whoever was in front by then, until the fourth
                # review of 2026-12-12.)
                _act("click", point, None, "left", None, None, amount, duration_s, 1, done)
                time.sleep(0.1)
                so_far = "the click went out, no text was typed"
                for _ in range(8):  # the window the click activates may still be on its way to the front
                    if user32.GetForegroundWindow():
                        break
                    time.sleep(0.05)
                else:
                    raise DesktopError(
                        f"no window is in front after the click; {so_far}. Take a new look "
                        "(screenshot, window list), then type without x and y"
                    )
                try:
                    # the stop keys and the person first: the look at the window in front can
                    # open the dialog that asks them about a program the click brought forward
                    presence.again("input type", so_far=so_far)
                    checked = _last_looks("type", None, None, None, text, so_far)
                    _refuse_elsewhere("type", None, checked, target, None, so_far)
                except DesktopError as exc:
                    if so_far not in str(exc):
                        # said by whoever refused, who knows nothing of the click ("Nothing was
                        # sent"): the caller would click again to type
                        said_so = re.sub(r"\b([Nn])othing was sent\b", r"\1o text was sent", str(exc))
                        exc.args = (
                            f"{said_so} [Before this, the click at ({point[0]}, {point[1]}) went "
                            "out; no text was typed. Look before clicking there again.]",
                        )
                    raise
                done.update(said)
                _act("type", None, None, button, text, None, amount, duration_s, repeat, done)
            else:
                _act(action, point, drag_end, button, text, keys, amount, duration_s, repeat, done)
        finally:
            if held:
                _send(*[_key(c, up=True) for c in reversed(held)])
        time.sleep(0.15)
        foreground = user32.GetForegroundWindow()
        done["foreground"] = _title(foreground) if foreground else ""
        return done


def _act(action, point, end, button, text, keys, amount, duration_s, repeat, done) -> None:
    if action in ("click", "double_click", "triple_click", "right_click", "move", "mouse_down", "mouse_up"):
        if action == "right_click":
            button = "right"
        if button not in _BUTTONS:
            raise DesktopError("button is left, right or middle")
        down, up = _BUTTONS[button]
        events = [_move_event(*point)] if point else []
        presses = {"click": 1, "right_click": 1, "double_click": 2, "triple_click": 3}.get(action, 0)
        for _ in range(presses):
            events += [_mouse(down), _mouse(up)]
        if action == "mouse_down":
            events += [_mouse(down)]
        elif action == "mouse_up":
            events += [_mouse(up)]
        if not events:
            raise DesktopError("give x and y")
        _send(*events)
    elif action == "drag":
        if point is None or end is None:
            raise DesktopError("drag needs x, y, to_x, to_y")
        down, up = _BUTTONS.get(button, _BUTTONS["left"])
        _send(_move_event(*point), _mouse(down))
        try:
            for step in range(1, 11):  # a few intermediate points so apps see a real drag
                time.sleep(0.02)
                _send(
                    _move_event(
                        point[0] + (end[0] - point[0]) * step // 10,
                        point[1] + (end[1] - point[1]) * step // 10,
                    )
                )
        finally:
            _send(_mouse(up))
        done["to_screen"] = list(end)
    elif action in ("scroll", "hscroll"):
        events = [_move_event(*point)] if point else []
        flag = 0x0800 if action == "scroll" else 0x01000  # WHEEL / HWHEEL
        events.append(_mouse(flag, data=int(amount) * 120))
        _send(*events)
    elif action == "type":
        if not text:
            raise DesktopError("type needs text")
        type_text(text)  # at a point: input_action clicks there first, and looks again
    elif action == "keys":
        if not keys:
            raise DesktopError("keys needs a combination such as ctrl+s or a sequence like 'tab tab enter'")
        for _ in range(int(repeat)):
            for combo in keys.split():
                press(combo)
                time.sleep(0.05)
        if repeat > 1:
            done["repeat"] = int(repeat)
    elif action == "hold_key":
        codes = [_vk(part) for part in keys.split("+") if part.strip()]
        held_for = max(0.05, min(float(duration_s), HOLD_MAX_S))
        _send(*[_key(c) for c in codes])
        try:
            time.sleep(held_for)
        finally:
            _send(*[_key(c, up=True) for c in reversed(codes)])
        done["held_s"] = round(held_for, 2)
    else:
        raise DesktopError("action is one of " + ", ".join(_INPUT_ACTIONS))


# --------------------------------------------------------------- clipboard


def clipboard_get(max_side: int = media.MAX_SIDE) -> dict:
    """{'kind': 'text'|'image'|'files'|'empty', ...}; images come back encoded."""
    _require_windows()
    from PIL import Image, ImageGrab

    try:
        grabbed = ImageGrab.grabclipboard()
    except OSError:
        grabbed = None
    if isinstance(grabbed, Image.Image):
        data, fmt, facts = media.encode_image(grabbed, max_side)
        return {"kind": "image", "image": (data, fmt), **facts}
    if isinstance(grabbed, list) and grabbed:
        return {"kind": "files", "files": grabbed}
    text = _clipboard_text()
    if text is None:
        return {"kind": "empty"}
    return {"kind": "text", "text": text}


def _open_clipboard() -> None:
    for _ in range(20):
        if user32.OpenClipboard(None):
            return
        time.sleep(0.05)
    raise DesktopError("the clipboard is busy (another program holds it)")


def _clipboard_text() -> str | None:
    user32.GetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    _open_clipboard()
    try:
        handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
        if not handle:
            return None
        pointer = kernel32.GlobalLock(handle)
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _set_clipboard(format_id: int, payload: bytes) -> None:
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    handle = kernel32.GlobalAlloc(0x0002, len(payload))  # GMEM_MOVEABLE
    pointer = kernel32.GlobalLock(handle)
    ctypes.memmove(pointer, payload, len(payload))
    kernel32.GlobalUnlock(handle)
    _open_clipboard()
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(format_id, handle):
            raise DesktopError("could not place data on the clipboard")
    finally:
        user32.CloseClipboard()


def clipboard_set(text: str | None = None, image_path: str | None = None) -> dict:
    _require_windows()
    if image_path:
        from PIL import Image

        with Image.open(image_path) as image:
            buffer = __import__("io").BytesIO()
            image.convert("RGB").save(buffer, "BMP")
        _set_clipboard(8, buffer.getvalue()[14:])  # CF_DIB: a BMP without its file header
        return {"kind": "image", "from": image_path}
    if text is None:
        raise DesktopError("give text or image_path")
    _set_clipboard(13, (text + "\0").encode("utf-16-le"))
    return {"kind": "text", "chars": len(text)}
