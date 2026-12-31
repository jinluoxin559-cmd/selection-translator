from __future__ import annotations

import ctypes
import logging
import math
import os
import queue
import re
import struct
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from typing import Callable, Optional

import win32api
import win32clipboard
import win32con
import win32gui
import win32process
from pynput import keyboard, mouse
from PySide6.QtCore import QBuffer, QIODevice, QObject, Signal
from PySide6.QtGui import QImage

from format_utils import html_to_structured_markdown


def _init_debug_logger() -> logging.Logger:
    logger = logging.getLogger("selection_translator")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    try:
        base_dir = (
            os.path.dirname(sys.executable)
            if getattr(sys, "frozen", False)
            else os.path.dirname(os.path.abspath(__file__))
        )
        log_path = os.path.join(base_dir, "selection_debug.log")
        handler = RotatingFileHandler(log_path, maxBytes=200 * 1024, backupCount=1, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    except Exception:
        pass
    return logger


_log = _init_debug_logger()

# Windows window classes where auto Ctrl+C should be skipped (desktop, taskbar, terminals)
IGNORED_WINDOW_CLASSES = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "NotifyIconOverflowWindow",
    "ConsoleWindowClass",
    "CASCADIA_HOSTING_WINDOW_CLASS",
    "VirtualConsoleClass",
    "mintty",
}

# Win32 SendInput & low-level keyboard hook constants
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
VK_LBUTTON = 0x01
VK_RBUTTON = 0x02
VK_MBUTTON = 0x04
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_ESCAPE = 0x1B
VK_INSERT = 0x2D
VK_C = 0x43
VK_V = 0x56
VK_X = 0x58
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
WM_COPY = 0x0301
SMTO_ABORTIFHUNG = 0x0002

_SYNTHETIC_EXTRA_INFO = 0x53454C54  # Tag our synthetic SendInput events ('SELT')
_LLKHF_INJECTED_MASK = 0x12         # LLKHF_INJECTED (0x10) | LLKHF_LOWER_IL_INJECTED (0x02)
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_SYSKEYDOWN = 0x0104
_WM_SYSKEYUP = 0x0105

# Office / WPS apps whose selection occasionally needs a second Ctrl+C retry after mouse-up
SLOW_COPY_EXES = {
    "wps.exe",
    "et.exe",
    "wpp.exe",
    "wpspdf.exe",
    "wpsoffice.exe",
    "winword.exe",
    "excel.exe",
    "powerpnt.exe",
}

# Spreadsheet apps/windows where dragging or double-clicking selects cells (not prose text);
# sending synthetic Ctrl+C leaves a persistent blue dashed copy border across cells.
SPREADSHEET_EXES = {
    "excel.exe",
    "et.exe",
}
SPREADSHEET_TITLE_KEYWORDS = (
    "企业微信-文档",
    "表格",
    "多维表",
    "电子表",
    "google sheets",
    "smartsheet",
    "excel",
    "wps 表格",
    ".xlsx",
    ".xls",
    ".csv",
)

# Normal apps that should never be misclassified as fullscreen screenshot overlays
NON_SCREENSHOT_EXES = {
    "wps.exe",
    "et.exe",
    "wpp.exe",
    "wpspdf.exe",
    "wpsoffice.exe",
    "winword.exe",
    "excel.exe",
    "powerpnt.exe",
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "code.exe",
    "notepad++.exe",
    "antigravity ide.exe",
}

# Dedicated screenshot tool process names (lowercase)
SCREENSHOT_TOOL_EXES = {
    "snipaste.exe",
    "pixpin.exe",
    "screenclippinghost.exe",
    "snippingtool.exe",
    "sharex.exe",
    "flameshot.exe",
    "fscapture.exe",
    "picpick.exe",
    "greenshot.exe",
    "lightshot.exe",
    "snip.exe",
}

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_kernel32 = ctypes.windll.kernel32


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("ki", _KEYBDINPUT),
        ("mi", _MOUSEINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


_user32 = ctypes.windll.user32
_SendInput = _user32.SendInput
_MapVirtualKeyW = _user32.MapVirtualKeyW
_GetAsyncKeyState = _user32.GetAsyncKeyState
_GetClipboardSequenceNumber = _user32.GetClipboardSequenceNumber
_GetGUIThreadInfo = _user32.GetGUIThreadInfo
_SendMessageTimeoutW = _user32.SendMessageTimeoutW


def _send_key_event(vk: int, key_up: bool = False) -> int:
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    scan = int(_MapVirtualKeyW(vk, 0))
    flags = KEYEVENTF_KEYUP if key_up else 0
    inp.union.ki = _KEYBDINPUT(vk, scan, flags, 0, _SYNTHETIC_EXTRA_INFO)
    return int(_SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)))


def _is_ctrl_alt_win_down() -> bool:
    return bool(
        (_GetAsyncKeyState(VK_CONTROL) & 0x8000)
        or (_GetAsyncKeyState(VK_LCONTROL) & 0x8000)
        or (_GetAsyncKeyState(VK_RCONTROL) & 0x8000)
        or (_GetAsyncKeyState(VK_MENU) & 0x8000)
        or (_GetAsyncKeyState(VK_LWIN) & 0x8000)
        or (_GetAsyncKeyState(VK_RWIN) & 0x8000)
    )


def _any_mouse_button_down() -> bool:
    return bool(
        (_GetAsyncKeyState(VK_LBUTTON) & 0x8000)
        or (_GetAsyncKeyState(VK_RBUTTON) & 0x8000)
        or (_GetAsyncKeyState(VK_MBUTTON) & 0x8000)
    )


def _wait_modifiers_released(
    max_wait: float = 0.12,
    abort_check: Optional[Callable[[], bool]] = None,
) -> bool:
    """Abort immediately on Ctrl/Alt/Win/mouse buttons (active shortcut or click); wait briefly for Shift."""
    deadline = time.monotonic() + max_wait
    while True:
        if abort_check and abort_check():
            return False
        if _is_ctrl_alt_win_down() or _any_mouse_button_down():
            return False
        shift_down = bool(_GetAsyncKeyState(VK_SHIFT) & 0x8000)
        if not shift_down:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.012)


def _send_ctrl_c(
    abort_check: Optional[Callable[[], bool]] = None,
    is_phys_lctrl_down: Optional[Callable[[], bool]] = None,
    slow_app: bool = False,
) -> int:
    """Send Ctrl+C tightly so VK_LCONTROL is held minimally and never breaks user Ctrl or mouse clicks."""
    if abort_check and abort_check():
        return 0
    if not _wait_modifiers_released(abort_check=abort_check):
        return 0
    if abort_check and abort_check():
        return 0

    d1, d2, d3 = (0.016, 0.020, 0.012) if slow_app else (0.008, 0.010, 0.006)
    sent = 0
    ctrl_injected = False
    try:
        r = _send_key_event(VK_LCONTROL, key_up=False)
        sent += r
        ctrl_injected = bool(r)
        if not ctrl_injected:
            return 0
        time.sleep(d1)
        if (abort_check and abort_check()) or _any_mouse_button_down():
            return 0
        sent += _send_key_event(VK_C, key_up=False)
        time.sleep(d2)
        sent += _send_key_event(VK_C, key_up=True)
        time.sleep(d3)
        if not (is_phys_lctrl_down and is_phys_lctrl_down()):
            sent += _send_key_event(VK_LCONTROL, key_up=True)
        ctrl_injected = False
        return sent
    finally:
        # Safety net: release injected VK_LCONTROL on early abort/exception UNLESS user holds Left Ctrl
        if ctrl_injected and not (is_phys_lctrl_down and is_phys_lctrl_down()):
            _send_key_event(VK_LCONTROL, key_up=True)


def send_escape() -> None:
    _send_key_event(VK_ESCAPE, key_up=False)
    time.sleep(0.015)
    _send_key_event(VK_ESCAPE, key_up=True)


def _get_hwnd_exe_name(hwnd: int) -> str:
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if not pid:
            return ""
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(512)
            size = wintypes.DWORD(len(buf))
            if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
        finally:
            _kernel32.CloseHandle(handle)
    except Exception:
        pass
    return ""


def _hwnd_matches_spreadsheet(hwnd: int) -> bool:
    if not hwnd:
        return False
    try:
        title = (win32gui.GetWindowText(hwnd) or "").lower()
        cls = (win32gui.GetClassName(hwnd) or "").lower()
        for text in (title, cls):
            if text and any(k in text for k in SPREADSHEET_TITLE_KEYWORDS):
                return True
        if "wedochost" in cls or "企业微信-文档" in cls:
            return True
    except Exception:
        pass
    return False


def _is_spreadsheet_window(
    hwnd: int,
    exe: str,
    x: Optional[int] = None,
    y: Optional[int] = None,
) -> bool:
    """Detect desktop spreadsheets AND embedded online spreadsheets (e.g. WeWork embedded
    'WXworkWindow - 企业微信-文档' child pane, pop-out '企业微信-文档', and browser sheet tabs)."""
    if exe in SPREADSHEET_EXES:
        return True
    if _hwnd_matches_spreadsheet(hwnd):
        return True
    # Check root owner (catches transient dropdowns/menus spawned by 企业微信-文档 like Qt51517QWindowToolSaveBits)
    try:
        root_owner = int(_GetAncestor(hwnd, _GA_ROOTOWNER))
        if root_owner and root_owner != hwnd and _hwnd_matches_spreadsheet(root_owner):
            return True
    except Exception:
        pass
    # Walk the parent chain from the cursor hit point (catches embedded WeWork Docs/Sheets inside WeWorkWindow!)
    if x is not None and y is not None:
        try:
            cur = win32gui.WindowFromPoint((int(x), int(y)))
            seen: set[int] = set()
            while cur and cur not in seen and len(seen) < 32:
                seen.add(cur)
                if _hwnd_matches_spreadsheet(cur):
                    return True
                cur = win32gui.GetParent(cur)
        except Exception:
            pass
    return False


def _is_fullscreen_topmost_overlay(hwnd: int) -> bool:
    """Universal detector for screenshot overlays (WeChat Alt+A, QQ, Feishu, DingTalk, Win+Shift+S, etc.)."""
    try:
        cls_name = win32gui.GetClassName(hwnd)
        if cls_name in IGNORED_WINDOW_CLASSES:
            return False

        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if not (ex_style & win32con.WS_EX_TOPMOST):
            return False

        style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
        # Normal titled windows have WS_CAPTION; screenshot overlays are borderless popups
        if (style & win32con.WS_CAPTION) == win32con.WS_CAPTION:
            return False

        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        w = right - left
        h = bottom - top

        mon = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
        mon_rect = win32api.GetMonitorInfo(mon)["Monitor"]
        mon_w = mon_rect[2] - mon_rect[0]
        mon_h = mon_rect[3] - mon_rect[1]

        return w >= mon_w - 20 and h >= mon_h - 20
    except Exception:
        return False


_GA_ROOT = 2
_GA_ROOTOWNER = 3
_GetAncestor = _user32.GetAncestor
_GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
_GetAncestor.restype = wintypes.HWND


# Windows built-in instant-close screenshot overlays (no persistent toolbar/highlight box)
_INSTANT_SCREENSHOT_EXES = {
    "screenclippinghost.exe",
    "snippingtool.exe",
}


def _is_screenshot_hwnd(hwnd: int) -> bool:
    if not hwnd:
        return False
    try:
        exe = _get_hwnd_exe_name(hwnd)
        if exe in SCREENSHOT_TOOL_EXES:
            return True
        if exe in NON_SCREENSHOT_EXES:
            return False
        if _is_fullscreen_topmost_overlay(hwnd):
            return True
    except Exception:
        pass
    return False


def is_interactive_screenshot_overlay(x: Optional[int] = None, y: Optional[int] = None) -> bool:
    """True when an interactive screenshot overlay with persistent highlight box/toolbar is active
    (WeChat / WXWork / Snipaste / QQ / PixPin / etc.), excluding instant-close Win+Shift+S."""
    try:
        fg = win32gui.GetForegroundWindow()
        if _is_screenshot_hwnd(fg) and _get_hwnd_exe_name(fg) not in _INSTANT_SCREENSHOT_EXES:
            return True
        if x is not None and y is not None:
            pt_hwnd = win32gui.WindowFromPoint((int(x), int(y)))
            if pt_hwnd:
                root = int(_GetAncestor(pt_hwnd, _GA_ROOT)) or pt_hwnd
                for cand in (root, pt_hwnd):
                    if cand and cand != fg and _is_screenshot_hwnd(cand):
                        if _get_hwnd_exe_name(cand) not in _INSTANT_SCREENSHOT_EXES:
                            return True
    except Exception:
        pass
    return False


def is_screenshot_tool_foreground(x: Optional[int] = None, y: Optional[int] = None) -> bool:
    """Detect active screenshot overlay via BOTH foreground window AND window under cursor (x, y).
    Snipaste / WXWork / WeChat overlays sometimes use WS_EX_NOACTIVATE or don't steal foreground
    on secondary monitors, so checking WindowFromPoint((x, y)) catches them reliably."""
    try:
        fg = win32gui.GetForegroundWindow()
        if _is_screenshot_hwnd(fg):
            return True
        if x is not None and y is not None:
            pt_hwnd = win32gui.WindowFromPoint((int(x), int(y)))
            if pt_hwnd:
                root = int(_GetAncestor(pt_hwnd, _GA_ROOT)) or pt_hwnd
                if root != fg and _is_screenshot_hwnd(root):
                    return True
                if pt_hwnd != root and pt_hwnd != fg and _is_screenshot_hwnd(pt_hwnd):
                    return True
    except Exception:
        pass
    return False


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


_gdi32 = ctypes.windll.gdi32
_user32.GetDC.argtypes = [wintypes.HWND]
_user32.GetDC.restype = wintypes.HDC
_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.ReleaseDC.restype = ctypes.c_int
_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi32.CreateCompatibleDC.restype = wintypes.HDC
_gdi32.DeleteDC.argtypes = [wintypes.HDC]
_gdi32.DeleteDC.restype = wintypes.BOOL
_gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC,
    ctypes.POINTER(_BITMAPINFO),
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.HANDLE,
    wintypes.DWORD,
]
_gdi32.CreateDIBSection.restype = wintypes.HBITMAP
_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi32.SelectObject.restype = wintypes.HGDIOBJ
_gdi32.BitBlt.argtypes = [
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.DWORD,
]
_gdi32.BitBlt.restype = wintypes.BOOL
_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteObject.restype = wintypes.BOOL


def grab_rect_png(left: int, top: int, right: int, bottom: int) -> bytes:
    """Capture exact physical-pixel screen region as PNG bytes using native GDI32 (zero MFC/win32ui dependency)."""
    w = right - left
    h = bottom - top
    if w < 16 or h < 16:
        return b""

    hdc_screen = _user32.GetDC(None)
    if not hdc_screen:
        return b""
    hdc_mem = _gdi32.CreateCompatibleDC(hdc_screen)
    if not hdc_mem:
        _user32.ReleaseDC(None, hdc_screen)
        return b""

    hbmp = None
    old_obj = None
    try:
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # Top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbmp = _gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits_ptr), None, 0)
        if not hbmp or not bits_ptr.value:
            return b""

        old_obj = _gdi32.SelectObject(hdc_mem, hbmp)
        ok = _gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, left, top, win32con.SRCCOPY)
        if not ok:
            return b""

        raw_bytes = ctypes.string_at(bits_ptr.value, w * h * 4)
        img = QImage(raw_bytes, w, h, w * 4, QImage.Format.Format_RGB32).copy()
        if max(img.width(), img.height()) > 1600:
            from PySide6.QtCore import Qt

            img = img.scaled(
                1600,
                1600,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        img.save(buf, "PNG")
        return bytes(buf.data())
    except Exception:
        return b""
    finally:
        if old_obj:
            try:
                _gdi32.SelectObject(hdc_mem, old_obj)
            except Exception:
                pass
        if hbmp:
            try:
                _gdi32.DeleteObject(hbmp)
            except Exception:
                pass
        try:
            _gdi32.DeleteDC(hdc_mem)
        except Exception:
            pass
        try:
            _user32.ReleaseDC(None, hdc_screen)
        except Exception:
            pass


def _read_clipboard_text(retries: int = 20, delay: float = 0.020) -> Optional[str]:
    for _ in range(retries):
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    return win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                return None
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(delay)
    return None


_GMEM_MOVEABLE = 0x0002
_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalUnlock.restype = wintypes.BOOL
_kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalSize.restype = ctypes.c_size_t
_kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalFree.restype = wintypes.HGLOBAL
_user32.OpenClipboard.argtypes = [wintypes.HWND]
_user32.OpenClipboard.restype = wintypes.BOOL
_user32.CloseClipboard.argtypes = []
_user32.CloseClipboard.restype = wintypes.BOOL
_user32.EmptyClipboard.argtypes = []
_user32.EmptyClipboard.restype = wintypes.BOOL
_user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
_user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = wintypes.HANDLE
_user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
_user32.SetClipboardData.restype = wintypes.HANDLE


def _write_clipboard_text(text: str) -> None:
    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
                return
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(0.015)


_CF_HTML_FORMAT = win32clipboard.RegisterClipboardFormat("HTML Format")
_CF_PNG_FORMAT = win32clipboard.RegisterClipboardFormat("PNG")
_CF_IMAGE_PNG_FORMAT = win32clipboard.RegisterClipboardFormat("image/png")
_CF_DIBV5 = getattr(win32con, "CF_DIBV5", 17)
# Windows 10/11 official clipboard privacy flags so restoring user's old clipboard never
# pollutes Win+V Clipboard History or triggers third-party clipboard monitor feedback loops
_CF_EXCLUDE_MONITOR = win32clipboard.RegisterClipboardFormat(
    "ExcludeClipboardContentFromMonitorProcessing"
)
_CF_CAN_INCLUDE_HISTORY = win32clipboard.RegisterClipboardFormat("CanIncludeInClipboardHistory")
_CF_CAN_UPLOAD_CLOUD = win32clipboard.RegisterClipboardFormat("CanUploadToCloudClipboard")
_DWORD_ZERO = struct.pack("<I", 0)
_LAST_RESTORE_CLIP_SEQ: int = -1


def is_clipboard_excluded_from_monitor() -> bool:
    """Lock-free check: True when clipboard was tagged by our own _restore_clipboard() or a privacy app."""
    try:
        return bool(_CF_EXCLUDE_MONITOR and _user32.IsClipboardFormatAvailable(_CF_EXCLUDE_MONITOR))
    except Exception:
        return False


def get_last_internal_restore_seq() -> int:
    return _LAST_RESTORE_CLIP_SEQ


def clipboard_has_image_format() -> bool:
    """Lock-free Win32 check so Qt never calls OleGetClipboard() on plain-text Ctrl+C."""
    try:
        for fmt in (
            win32con.CF_DIB,
            _CF_DIBV5,
            win32con.CF_BITMAP,
            _CF_PNG_FORMAT,
            _CF_IMAGE_PNG_FORMAT,
        ):
            if fmt and _user32.IsClipboardFormatAvailable(fmt):
                return True
    except Exception:
        pass
    return False


@dataclass
class _ClipboardSnapshot:
    text: Optional[str] = None
    html: Optional[bytes] = None
    hdrop: Optional[bytes] = None
    dib: Optional[bytes] = None

    @property
    def has_data(self) -> bool:
        return (
            self.text is not None
            or self.html is not None
            or self.hdrop is not None
            or self.dib is not None
        )


def _set_raw_clipboard_bytes_unlocked(fmt: int, data: bytes) -> bool:
    """Set arbitrary bytes into an ALREADY OPEN clipboard using Moveable HGLOBAL."""
    if not data:
        return False
    hmem = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
    if not hmem:
        return False
    ptr = _kernel32.GlobalLock(hmem)
    if not ptr:
        _kernel32.GlobalFree(hmem)
        return False
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        _kernel32.GlobalUnlock(hmem)
    if _user32.SetClipboardData(fmt, hmem):
        return True
    _kernel32.GlobalFree(hmem)
    return False


def _mark_restore_invisible_to_history_unlocked() -> None:
    """Tag restored clipboard so Win+V history / cloud sync ignore our internal restore."""
    for fmt in (_CF_EXCLUDE_MONITOR, _CF_CAN_INCLUDE_HISTORY, _CF_CAN_UPLOAD_CLOUD):
        if fmt:
            try:
                _set_raw_clipboard_bytes_unlocked(fmt, _DWORD_ZERO)
            except Exception:
                pass


def _read_snapshot_unlocked() -> _ClipboardSnapshot:
    """Read current clipboard formats while caller already holds OpenClipboard."""
    snap = _ClipboardSnapshot()
    if _user32.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
        try:
            snap.text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
        except Exception:
            snap.text = None
    if _CF_HTML_FORMAT and _user32.IsClipboardFormatAvailable(_CF_HTML_FORMAT):
        try:
            raw = win32clipboard.GetClipboardData(_CF_HTML_FORMAT)
            if isinstance(raw, (bytes, bytearray)):
                snap.html = bytes(raw)
            elif isinstance(raw, str):
                snap.html = raw.encode("utf-8", errors="ignore")
        except Exception:
            snap.html = None
    if snap.text is None and snap.html is None:
        if _user32.IsClipboardFormatAvailable(win32con.CF_HDROP):
            hdrop = _user32.GetClipboardData(win32con.CF_HDROP)
            if hdrop:
                size = _kernel32.GlobalSize(hdrop)
                if size:
                    ptr = _kernel32.GlobalLock(hdrop)
                    if ptr:
                        try:
                            snap.hdrop = ctypes.string_at(ptr, size)
                        finally:
                            _kernel32.GlobalUnlock(hdrop)
        elif _user32.IsClipboardFormatAvailable(win32con.CF_DIB):
            try:
                dib = win32clipboard.GetClipboardData(win32con.CF_DIB)
                if isinstance(dib, (bytes, bytearray)):
                    snap.dib = bytes(dib)
            except Exception:
                snap.dib = None
    return snap


def _snapshot_clipboard(retries: int = 10, delay: float = 0.015) -> Optional[_ClipboardSnapshot]:
    """Atomically capture current clipboard content inside a single OpenClipboard lock."""
    for _ in range(retries):
        if not _user32.OpenClipboard(None):
            time.sleep(delay)
            continue
        try:
            return _read_snapshot_unlocked()
        except Exception:
            time.sleep(delay)
        finally:
            _user32.CloseClipboard()
    return None


def _snapshot_and_clear_clipboard(
    retries: int = 10,
    delay: float = 0.015,
    abort_check: Optional[Callable[[], bool]] = None,
) -> tuple[Optional[_ClipboardSnapshot], int]:
    """Atomically snapshot user's clipboard and empty it inside a single OpenClipboard lock.
    Returns (snap, empty_seq) on success, or (None, -1) if locked/aborted without modifying clipboard."""
    for _ in range(retries):
        if abort_check and abort_check():
            return None, -1
        if not _user32.OpenClipboard(None):
            time.sleep(delay)
            continue
        try:
            if abort_check and abort_check():
                return None, -1
            snap = _read_snapshot_unlocked()
            if not _user32.EmptyClipboard():
                return None, -1
            empty_seq = int(_GetClipboardSequenceNumber())
            return snap, empty_seq
        except Exception:
            time.sleep(delay)
        finally:
            _user32.CloseClipboard()
    return None, -1


def _clear_clipboard(retries: int = 15, delay: float = 0.015) -> bool:
    """Empty the clipboard before sending Ctrl+C so stale previously-copied text can never leak."""
    for _ in range(retries):
        if not _user32.OpenClipboard(None):
            time.sleep(delay)
            continue
        try:
            return bool(_user32.EmptyClipboard())
        except Exception:
            return False
        finally:
            _user32.CloseClipboard()
    return False


def _clipboard_has_text_or_html() -> bool:
    """Lock-free check whether target app has populated text or HTML format."""
    try:
        if _user32.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
            return True
        if _CF_HTML_FORMAT and _user32.IsClipboardFormatAvailable(_CF_HTML_FORMAT):
            return True
    except Exception:
        pass
    return False


def _read_clipboard_text_and_html_atomic(
    retries: int = 12, delay: float = 0.015
) -> tuple[Optional[str], Optional[bytes], int]:
    """Read CF_UNICODETEXT and HTML Format from the exact same clipboard snapshot."""
    for _ in range(retries):
        if not _user32.OpenClipboard(None):
            time.sleep(delay)
            continue
        try:
            text: Optional[str] = None
            html: Optional[bytes] = None
            if _user32.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                try:
                    text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                except Exception:
                    text = None
            if _CF_HTML_FORMAT and _user32.IsClipboardFormatAvailable(_CF_HTML_FORMAT):
                try:
                    raw = win32clipboard.GetClipboardData(_CF_HTML_FORMAT)
                    if isinstance(raw, (bytes, bytearray)):
                        html = bytes(raw)
                    elif isinstance(raw, str):
                        html = raw.encode("utf-8", errors="ignore")
                except Exception:
                    html = None
            seq_now = int(_GetClipboardSequenceNumber())
            return text, html, seq_now
        except Exception:
            time.sleep(delay)
        finally:
            _user32.CloseClipboard()
    return None, None, int(_GetClipboardSequenceNumber())


def _restore_clipboard(
    snap: _ClipboardSnapshot,
    retries: int = 8,
    delay: float = 0.015,
    expected_seq: Optional[int] = None,
    abort_check: Optional[Callable[[], bool]] = None,
) -> bool:
    """Restore user's previous clipboard snapshot without polluting Win+V or overwriting user Ctrl+C."""
    if not snap.has_data:
        return False
    for _ in range(retries):
        if abort_check and abort_check():
            return False
        if not _user32.OpenClipboard(None):
            time.sleep(delay)
            continue
        restored_ok = False
        try:
            if abort_check and abort_check():
                return False
            if expected_seq is not None and int(_GetClipboardSequenceNumber()) != expected_seq:
                return False
            _user32.EmptyClipboard()
            if snap.text is not None or snap.html is not None:
                if snap.text is not None:
                    win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, snap.text)
                if snap.html is not None and _CF_HTML_FORMAT:
                    _set_raw_clipboard_bytes_unlocked(_CF_HTML_FORMAT, snap.html)
            elif snap.hdrop is not None:
                _set_raw_clipboard_bytes_unlocked(win32con.CF_HDROP, snap.hdrop)
            elif snap.dib is not None:
                _set_raw_clipboard_bytes_unlocked(win32con.CF_DIB, snap.dib)
            _mark_restore_invisible_to_history_unlocked()
            restored_ok = True
        except Exception:
            time.sleep(delay)
        finally:
            _user32.CloseClipboard()
        if restored_ok:
            # Record AFTER CloseClipboard() because Windows synthesizes CF_BITMAP/CF_DIBV5 on close
            global _LAST_RESTORE_CLIP_SEQ
            _LAST_RESTORE_CLIP_SEQ = int(_GetClipboardSequenceNumber())
            return True
    return False


def _html_matches_plain_text(rich_md: str, plain_text: Optional[str]) -> bool:
    """Sanity check that parsed CF_HTML actually corresponds to CF_UNICODETEXT."""
    if not plain_text:
        return True
    norm_plain = re.sub(r"\W+", "", plain_text).lower()
    norm_rich = re.sub(r"\W+", "", rich_md).lower()
    if len(norm_plain) < 4 or len(norm_rich) < 4:
        return True
    # Check whether the start or middle snippet of plain_text appears in rich_md
    probe_len = min(12, max(4, len(norm_plain) // 3))
    head = norm_plain[:probe_len]
    tail = norm_plain[-probe_len:]
    return (head in norm_rich) or (tail in norm_rich)


def _read_clipboard_html(retries: int = 5, delay: float = 0.015) -> Optional[bytes]:
    for _ in range(retries):
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(_CF_HTML_FORMAT):
                    data = win32clipboard.GetClipboardData(_CF_HTML_FORMAT)
                    if isinstance(data, (bytes, bytearray)):
                        return bytes(data)
                    if isinstance(data, str):
                        return data.encode("utf-8", errors="ignore")
                return None
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(delay)
    return None


def get_clipboard_text() -> str:
    return (_read_clipboard_text() or "").strip("\r\n")


def get_clipboard_content() -> tuple[str, bool]:
    """Return (text, is_rich_markdown) from current clipboard, preserving rich WPS/Web formatting."""
    raw_html = _read_clipboard_html(retries=4, delay=0.012)
    if raw_html:
        md = html_to_structured_markdown(raw_html)
        if md:
            return md, True
    text = (_read_clipboard_text() or "").strip("\r\n")
    return text, False


class SelectionWatcher(QObject):
    """Watches global mouse drag / double-click selections and screenshot-tool region drags."""

    text_selected = Signal(str, int, int, bool)
    lazy_selection_ready = Signal(int, int, int)
    lazy_text_captured = Signal(str, int, int, bool)
    screenshot_region_selected = Signal(int, int, int, int, int, int)
    outside_mouse_down = Signal(int, int)

    def __init__(self, is_own_point: Callable[[int, int], bool], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._is_own_point = is_own_point
        self._enabled = True
        self._screenshot_enabled = True
        self._double_click_enabled = True
        self._skip_spreadsheets = True
        self._listener: Optional[mouse.Listener] = None
        self._kb_listener: Optional[keyboard.Listener] = None
        self._hook_lock = threading.Lock()
        self._capture_lock = threading.Lock()
        self._capture_seq = 0
        self._any_mouse_btn_down: bool = False

        # Offload ALL mouse click processing off the synchronous WH_MOUSE_LL hook thread
        self._mouse_event_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._mouse_worker = threading.Thread(target=self._mouse_event_loop, daemon=True)
        self._mouse_worker.start()

        # Physical keyboard state tracked via WH_KEYBOARD_LL (ignoring our own injected events)
        self._phys_lctrl_down: bool = False
        self._phys_rctrl_down: bool = False
        self._last_phys_ctrl_time: float = 0.0
        self._last_phys_copy_time: float = 0.0
        self._last_phys_paste_time: float = 0.0
        self._last_phys_key_time: float = 0.0

        self._press_pos: Optional[tuple[int, int]] = None
        self._press_time: float = 0.0
        self._last_release_pos: Optional[tuple[int, int]] = None
        self._last_release_time: float = 0.0

        # Active screenshot selection rect while screenshot overlay stays open (supports blue-dot resizing!)
        self._active_shot_rect: Optional[tuple[int, int, int, int]] = None
        self._active_shot_time: float = 0.0

        self._last_hook_event_time: float = time.monotonic()
        self._last_polled_cursor_pos: Optional[tuple[int, int]] = None
        self._last_rehook_time: float = 0.0
        self._suppress_clip_watch_until: float = 0.0

    def reset_active_shot_rect(self) -> None:
        self._active_shot_rect = None

    def is_internal_clipboard_busy(self) -> bool:
        return time.monotonic() < self._suppress_clip_watch_until

    @property
    def last_internal_clip_seq(self) -> int:
        return _LAST_RESTORE_CLIP_SEQ

    @property
    def last_phys_key_time(self) -> float:
        return self._last_phys_key_time

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled

    def set_screenshot_enabled(self, enabled: bool) -> None:
        self._screenshot_enabled = enabled

    def set_double_click_enabled(self, enabled: bool) -> None:
        self._double_click_enabled = enabled

    def set_skip_spreadsheets(self, enabled: bool) -> None:
        self._skip_spreadsheets = enabled

    def _is_phys_lctrl_down(self) -> bool:
        return self._phys_lctrl_down

    def _is_phys_ctrl_down_healed(self) -> bool:
        """Check if physical Ctrl is down, auto-healing stale hook state (e.g. after UAC/Lock)."""
        if self._phys_lctrl_down and not (_GetAsyncKeyState(VK_LCONTROL) & 0x8000):
            self._phys_lctrl_down = False
        if self._phys_rctrl_down and not (_GetAsyncKeyState(VK_RCONTROL) & 0x8000):
            self._phys_rctrl_down = False
        if self._phys_lctrl_down or self._phys_rctrl_down:
            return True
        return bool(
            (_GetAsyncKeyState(VK_CONTROL) & 0x8000)
            or (_GetAsyncKeyState(VK_LCONTROL) & 0x8000)
            or (_GetAsyncKeyState(VK_RCONTROL) & 0x8000)
        )

    def _on_kb_filter(self, msg: int, data) -> bool:
        """O(1) WH_KEYBOARD_LL filter tracking ONLY real physical keystrokes.
        Always returns False so pynput skips KeyTranslator/ToUnicodeEx without suppressing OS keys."""
        try:
            flags = int(data.flags)
            extra = data.dwExtraInfo or 0
            if (flags & _LLKHF_INJECTED_MASK) or extra == _SYNTHETIC_EXTRA_INFO:
                return False

            vk = int(data.vkCode)
            now = time.monotonic()
            if msg in (_WM_KEYDOWN, _WM_SYSKEYDOWN):
                self._last_phys_key_time = now
                if vk == VK_LCONTROL:
                    self._phys_lctrl_down = True
                    self._last_phys_ctrl_time = now
                elif vk == VK_RCONTROL:
                    self._phys_rctrl_down = True
                    self._last_phys_ctrl_time = now
                elif vk == VK_CONTROL:
                    self._phys_lctrl_down = True
                    self._last_phys_ctrl_time = now
                elif vk in (VK_C, VK_X, VK_INSERT, VK_V):
                    ctrl_down = (
                        self._phys_lctrl_down
                        or self._phys_rctrl_down
                        or bool(_GetAsyncKeyState(VK_CONTROL) & 0x8000)
                    )
                    if ctrl_down:
                        if vk in (VK_C, VK_X, VK_INSERT):
                            self._last_phys_copy_time = now
                        elif vk == VK_V:
                            self._last_phys_paste_time = now
            elif msg in (_WM_KEYUP, _WM_SYSKEYUP):
                if vk == VK_LCONTROL:
                    self._phys_lctrl_down = False
                elif vk == VK_RCONTROL:
                    self._phys_rctrl_down = False
                elif vk == VK_CONTROL:
                    self._phys_lctrl_down = False
                    self._phys_rctrl_down = False
        except Exception:
            pass
        return False

    def start(self) -> None:
        with self._hook_lock:
            if self._listener is None or not self._listener.is_alive():
                self._last_hook_event_time = time.monotonic()
                self._listener = mouse.Listener(on_move=self._on_move, on_click=self._on_click)
                self._listener.daemon = True
                self._listener.start()
            if self._kb_listener is None or not self._kb_listener.is_alive():
                self._phys_lctrl_down = False
                self._phys_rctrl_down = False
                self._kb_listener = keyboard.Listener(win32_event_filter=self._on_kb_filter)
                self._kb_listener.daemon = True
                self._kb_listener.start()

    def stop(self) -> None:
        with self._hook_lock:
            if self._listener is not None:
                try:
                    self._listener.stop()
                except Exception:
                    pass
                self._listener = None
            if self._kb_listener is not None:
                try:
                    self._kb_listener.stop()
                except Exception:
                    pass
                self._kb_listener = None
            self._phys_lctrl_down = False
            self._phys_rctrl_down = False
            self._any_mouse_btn_down = False

    def restart(self) -> None:
        self.stop()
        self._press_pos = None
        self._last_rehook_time = time.monotonic()
        self.start()

    def check_hook_health(self) -> bool:
        """Detect Windows silently unhooking WH_MOUSE_LL / WH_KEYBOARD_LL and auto-rehook."""
        if not self._enabled and not self._screenshot_enabled:
            return True

        now = time.monotonic()
        if (
            self._listener is None
            or not self._listener.is_alive()
            or self._kb_listener is None
            or not self._kb_listener.is_alive()
        ):
            if now - self._last_rehook_time > 5.0:
                self.restart()
                return False
            return True

        try:
            pos = win32api.GetCursorPos()
        except Exception:
            return True

        # Clear stale screenshot rect if screenshot overlay was dismissed via Esc / right-click
        if self._active_shot_rect is not None and not is_screenshot_tool_foreground(pos[0], pos[1]):
            self._active_shot_rect = None

        if self._last_polled_cursor_pos is None:
            self._last_polled_cursor_pos = pos
            return True

        if pos != self._last_polled_cursor_pos:
            self._last_polled_cursor_pos = pos
            # Cursor moved on screen, yet our WH_MOUSE_LL hook hasn't received any event recently
            if now - self._last_hook_event_time > 3.5 and now - self._last_rehook_time > 5.0:
                self.restart()
                return False

        return True

    def _on_move(self, _x: int, _y: int) -> None:
        # Must stay O(1) with zero Win32/Qt calls so Windows never times out WH_MOUSE_LL
        self._last_hook_event_time = time.monotonic()

    def _on_click(self, x: int, y: int, button: mouse.Button, pressed: bool) -> None:
        """Runs synchronously inside Windows WH_MOUSE_LL — MUST return in microseconds with zero
        cross-process Win32 calls, zero Qt signal locks, and zero thread spawns."""
        now = time.monotonic()
        self._last_hook_event_time = now
        if button in (mouse.Button.left, mouse.Button.right, mouse.Button.middle):
            self._any_mouse_btn_down = bool(pressed)

        own = self._is_own_point(x, y)
        if pressed and not own:
            # Immediately preempt any pending/in-flight synthetic Ctrl+C before a new click arrives
            self._capture_seq += 1

        self._mouse_event_queue.put_nowait((x, y, button, pressed, own, now))

    def _mouse_event_loop(self) -> None:
        while True:
            try:
                x, y, button, pressed, own, now = self._mouse_event_queue.get()
                self._process_mouse_event(x, y, button, pressed, own, now)
            except Exception:
                pass

    def _process_mouse_event(
        self, x: int, y: int, button: mouse.Button, pressed: bool, own: bool, now: float
    ) -> None:
        if pressed:
            if own:
                # Never treat clicks/drags inside our own popup/icon/resize grip as text selection
                self._press_pos = None
                return
            self.outside_mouse_down.emit(x, y)

            # Right-click cancels Snipaste/WeChat screenshot mode -> clear cached selection rect
            if button == mouse.Button.right:
                self._active_shot_rect = None
                return

            if button == mouse.Button.left and (self._enabled or self._screenshot_enabled):
                self._press_pos = (x, y)
                self._press_time = now
            return

        # Mouse button released
        if button != mouse.Button.left or (not self._enabled and not self._screenshot_enabled):
            return

        if own:
            self._press_pos = None
            return

        press_pos = self._press_pos
        press_time = self._press_time
        is_drag = False
        is_double_click = False

        if press_pos is not None:
            dist = math.hypot(x - press_pos[0], y - press_pos[1])
            elapsed = now - press_time
            # Require >= 14px drag (and either >= 45ms or >= 22px) so rapid cell clicking with slight
            # mouse jitter in spreadsheets never accidentally triggers synthetic Ctrl+C
            if dist >= 14 and elapsed < 60.0 and (elapsed >= 0.045 or dist >= 22):
                is_drag = True

        if not is_drag and self._double_click_enabled and self._last_release_pos is not None:
            click_dist = math.hypot(x - self._last_release_pos[0], y - self._last_release_pos[1])
            click_gap = now - self._last_release_time
            if click_dist <= 6 and click_gap <= 0.42:
                is_double_click = True

        self._last_release_pos = (x, y)
        self._last_release_time = now
        self._press_pos = None

        if is_drag or is_double_click:
            self._capture_seq += 1
            seq = self._capture_seq
            threading.Thread(
                target=self._handle_release,
                args=(seq, press_pos, x, y, is_drag, is_double_click, now),
                daemon=True,
            ).start()

    def _update_or_create_shot_rect(
        self, press_pos: tuple[int, int], release_pos: tuple[int, int]
    ) -> Optional[tuple[int, int, int, int]]:
        """Track initial drag or handle/move adjustment of an existing Snipaste/WeChat selection box."""
        px, py = press_pos
        rx, ry = release_pos
        now = time.monotonic()

        # Expire stale rect if overlay was used long ago
        if self._active_shot_rect is not None and now - self._active_shot_time > 60.0:
            self._active_shot_rect = None

        if self._active_shot_rect is not None:
            l, t, r, b = self._active_shot_rect
            tol = 18
            on_left = abs(px - l) <= tol and (t - tol <= py <= b + tol)
            on_right = abs(px - r) <= tol and (t - tol <= py <= b + tol)
            on_top = abs(py - t) <= tol and (l - tol <= px <= r + tol)
            on_bottom = abs(py - b) <= tol and (l - tol <= px <= r + tol)
            inside = (l + tol < px < r - tol) and (t + tol < py < b - tol)

            if on_left or on_right or on_top or on_bottom:
                nl, nt, nr, nb = l, t, r, b
                if on_left:
                    nl = rx
                elif on_right:
                    nr = rx
                if on_top:
                    nt = ry
                elif on_bottom:
                    nb = ry
                left, right = min(nl, nr), max(nl, nr)
                top, bottom = min(nt, nb), max(nt, nb)
                if right - left >= 20 and bottom - top >= 16:
                    self._active_shot_rect = (left, top, right, bottom)
                    self._active_shot_time = now
                    return self._active_shot_rect
                return None

            if inside:
                dx, dy = rx - px, ry - py
                self._active_shot_rect = (l + dx, t + dy, r + dx, b + dy)
                self._active_shot_time = now
                return self._active_shot_rect

        # Fresh box drag
        rect_w = abs(rx - px)
        rect_h = abs(ry - py)
        if rect_w < 20 or rect_h < 12:
            return None
        left = min(px, rx)
        top = min(py, ry)
        right = max(px, rx)
        bottom = max(py, ry)
        self._active_shot_rect = (left, top, right, bottom)
        self._active_shot_time = now
        return self._active_shot_rect

    def _handle_release(
        self,
        seq: int,
        press_pos: Optional[tuple[int, int]],
        x: int,
        y: int,
        is_drag: bool,
        is_double_click: bool,
        release_time: float,
    ) -> None:
        # Check screenshot overlay via BOTH foreground window AND WindowFromPoint at press/release coords!
        # Checking press_pos as well catches overlays that close on release.
        is_shot = is_screenshot_tool_foreground(x, y) or (
            press_pos is not None and is_screenshot_tool_foreground(press_pos[0], press_pos[1])
        )
        if is_shot:
            if is_drag and press_pos is not None and self._screenshot_enabled:
                rect = self._update_or_create_shot_rect(press_pos, (x, y))
                if rect and seq == self._capture_seq:
                    left, top, right, bottom = rect
                    _log.info("screenshot_region rect=(%d,%d,%d,%d)", left, top, right, bottom)
                    self.screenshot_region_selected.emit(left, top, right, bottom, x, y)
            else:
                _log.info("skip text_capture in screenshot_tool is_drag=%s is_dbl=%s", is_drag, is_double_click)
            return

        self._active_shot_rect = None
        if self._enabled and (is_drag or is_double_click):
            self._capture_selected_text(seq, press_pos, x, y, release_time, is_double_click=is_double_click)

    def _wait_clipboard_text(
        self,
        empty_seq: int,
        seq: int,
        max_wait_s: float = 0.26,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Wait until target app both bumps sequence number AND populates text/HTML into emptied clipboard."""
        deadline = time.monotonic() + max_wait_s
        while time.monotonic() < deadline:
            if seq != self._capture_seq or not self._enabled or (abort_check and abort_check()):
                return False
            time.sleep(0.012)
            if _GetClipboardSequenceNumber() != empty_seq and _clipboard_has_text_or_html():
                if seq != self._capture_seq or not self._enabled or (abort_check and abort_check()):
                    return False
                return True
        return False

    def _point_matches_pid(self, x: int, y: int, target_pid: int) -> bool:
        try:
            pt_hwnd = win32gui.WindowFromPoint((int(x), int(y)))
            if not pt_hwnd:
                return True
            root = int(_GetAncestor(pt_hwnd, _GA_ROOT)) or pt_hwnd
            _, pt_pid = win32process.GetWindowThreadProcessId(root)
            return not pt_pid or pt_pid == target_pid
        except Exception:
            return True

    def _capture_selected_text(
        self,
        seq: int,
        press_pos: Optional[tuple[int, int]],
        x: int,
        y: int,
        release_time: float,
        is_double_click: bool = False,
    ) -> None:
        # Yield briefly after mouse-up so (1) target app finalizes selection AND (2) if the user is
        # immediately pressing Ctrl+C / Ctrl+V / typing / clicking again, we abort BEFORE touching anything!
        if self._any_mouse_btn_down and not _any_mouse_button_down():
            self._any_mouse_btn_down = False
        if (
            self._any_mouse_btn_down
            or self._is_phys_ctrl_down_healed()
            or (release_time - self._last_phys_copy_time) < 0.25
        ):
            _log.info("skip pre_ctrl_active")
            return

        pre_wait_deadline = release_time + 0.15
        while True:
            if seq != self._capture_seq or not self._enabled or self._any_mouse_btn_down:
                return
            if self._is_phys_ctrl_down_healed() or self._last_phys_key_time >= release_time:
                _log.info(
                    "skip user_key_after_select dt_ms=%d ctrl=%s",
                    int((time.monotonic() - release_time) * 1000),
                    self._phys_lctrl_down or self._phys_rctrl_down,
                )
                return
            remaining = pre_wait_deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.015, remaining))

        exe = ""
        cls_name = ""
        try:
            hwnd = win32gui.GetForegroundWindow()
            if not hwnd:
                return
            _, fg_pid = win32process.GetWindowThreadProcessId(hwnd)
            if fg_pid == os.getpid():
                return
            cls_name = win32gui.GetClassName(hwnd)
            exe = _get_hwnd_exe_name(hwnd)
            if cls_name in IGNORED_WINDOW_CLASSES or exe == "explorer.exe":
                _log.info("skip ignored_window exe=%s cls=%s", exe, cls_name)
                return
            if self._skip_spreadsheets and (
                _is_spreadsheet_window(hwnd, exe, x, y)
                or (press_pos is not None and _is_spreadsheet_window(hwnd, exe, press_pos[0], press_pos[1]))
            ):
                if is_double_click:
                    _log.info("skip spreadsheet_double_click exe=%s cls=%s", exe, cls_name)
                    return
                # In online docs / spreadsheets, NEVER auto-send Ctrl+C on drag (avoids stuck dashed copy
                # borders on cells). Instead show the non-activating '译' button and copy ONLY if clicked!
                if seq == self._capture_seq and self._enabled:
                    _log.info("lazy_select_ready exe=%s cls=%s hwnd=%d", exe, cls_name, hwnd)
                    self.lazy_selection_ready.emit(x, y, hwnd)
                return
            # Guard against sending Ctrl+C to a completely different foreground window (which may
            # still hold an older selection) if the dragged window never activated
            end_ok = self._point_matches_pid(x, y, fg_pid)
            start_ok = press_pos is not None and self._point_matches_pid(press_pos[0], press_pos[1], fg_pid)
            if not end_ok and not start_ok:
                _log.info("skip fg_mismatch exe=%s cls=%s", exe, cls_name)
                return
        except Exception as exc:
            _log.info("skip hwnd_error err=%s", exc)
            return

        # Wait briefly if a previous obsolete capture is winding down (it exits within ~15ms)
        if not self._capture_lock.acquire(timeout=0.30):
            return

        def user_intervened() -> bool:
            return (
                seq != self._capture_seq
                or not self._enabled
                or self._any_mouse_btn_down
                or self._phys_lctrl_down
                or self._phys_rctrl_down
                or self._last_phys_key_time >= release_time
            )

        def user_copied() -> bool:
            return self._last_phys_copy_time >= release_time

        t0 = time.monotonic()
        snap: Optional[_ClipboardSnapshot] = None
        cleared = False
        restored = False
        empty_seq = -1
        sent = 0
        slow_app = exe in SLOW_COPY_EXES
        try:
            if user_intervened() or self._is_phys_ctrl_down_healed():
                _log.info("skip user_key_before_clip exe=%s cls=%s", exe, cls_name)
                return

            self._suppress_clip_watch_until = time.monotonic() + 1.5

            # 1+2. Atomically snapshot user's previous clipboard AND empty it inside ONE lock
            # so stale previously-copied text can NEVER leak and user shortcuts never race in between.
            snap, empty_seq = _snapshot_and_clear_clipboard(
                retries=10, delay=0.015, abort_check=user_intervened
            )
            if snap is None:
                _log.info("skip clip_snapshot_or_abort exe=%s cls=%s", exe, cls_name)
                return
            cleared = True

            sent = _send_ctrl_c(
                abort_check=user_intervened,
                is_phys_lctrl_down=self._is_phys_lctrl_down,
                slow_app=slow_app,
            )
            changed = bool(sent) and self._wait_clipboard_text(
                empty_seq, seq, max_wait_s=0.26, abort_check=user_intervened
            )
            method = "ctrl_c_1"

            if not changed and not user_intervened() and slow_app:
                # Only retry once for slow Office/WPS apps so blank drags don't hold clipboard long
                time.sleep(0.05)
                if not user_intervened():
                    sent = _send_ctrl_c(
                        abort_check=user_intervened,
                        is_phys_lctrl_down=self._is_phys_lctrl_down,
                        slow_app=True,
                    )
                    changed = bool(sent) and self._wait_clipboard_text(
                        empty_seq, seq, max_wait_s=0.22, abort_check=user_intervened
                    )
                    if changed:
                        method = "ctrl_c_2"

            if not changed:
                _log.info(
                    "no_clip_change exe=%s cls=%s sent=%d user_key=%s elapsed_ms=%d",
                    exe,
                    cls_name,
                    sent,
                    user_intervened(),
                    int((time.monotonic() - t0) * 1000),
                )
                return

            # Brief settle so WPS/Office/Chrome finishes populating secondary formats (CF_HTML)
            time.sleep(0.020)
            new_text, new_html, captured_seq = _read_clipboard_text_and_html_atomic(retries=10, delay=0.015)

            # Immediately restore user's original clipboard snapshot UNLESS user manually pressed Ctrl+C/X
            # or another app already updated the clipboard since captured_seq.
            if snap.has_data:
                if not user_copied():
                    did_restore = _restore_clipboard(
                        snap,
                        expected_seq=captured_seq,
                        abort_check=user_copied,
                    )
                    if not did_restore:
                        _log.info("skip_restore_seq_or_copy exe=%s cls=%s", exe, cls_name)
                else:
                    _log.info("skip_restore_user_copy exe=%s cls=%s", exe, cls_name)
                # Mark handled so finally: never overrides an intentional skip
                restored = True

            rich_md = html_to_structured_markdown(new_html) if new_html else None
            if rich_md and _html_matches_plain_text(rich_md, new_text):
                cleaned = rich_md
                is_rich = True
            else:
                cleaned = (new_text or "").strip("\r\n")
                is_rich = False

            prev_len = len((snap.text or "").strip("\r\n"))
            same_as_prev = bool(
                snap.text is not None and cleaned == snap.text.strip("\r\n")
            )
            _log.info(
                "captured exe=%s cls=%s method=%s rich=%s text_len=%d prev_len=%d same_as_prev=%s user_copy=%s elapsed_ms=%d",
                exe,
                cls_name,
                method,
                is_rich,
                len(cleaned),
                prev_len,
                same_as_prev,
                user_copied(),
                int((time.monotonic() - t0) * 1000),
            )
            if cleaned.strip() and seq == self._capture_seq and not user_copied():
                self.text_selected.emit(cleaned, x, y, is_rich)
        finally:
            # Always restore user's original clipboard on abort/no_clip_change unless user manually copied
            if cleared and not restored and snap is not None and snap.has_data:
                if not user_copied():
                    # Only skip expected_seq check when we aborted mid-flight after sending our own Ctrl+C
                    # (so Ctrl+V still pastes user's original clipboard) AND no new screenshot arrived.
                    exp_seq = (
                        None
                        if (sent > 0 and user_intervened() and not clipboard_has_image_format())
                        else empty_seq
                    )
                    _restore_clipboard(
                        snap,
                        expected_seq=exp_seq,
                        abort_check=user_copied,
                    )
            self._suppress_clip_watch_until = time.monotonic() + 0.25
            self._capture_lock.release()

    def capture_on_demand(self, target_hwnd: int, anchor_x: int, anchor_y: int) -> None:
        """Triggered ONLY when the user explicitly clicks the lazy '译' icon in an online doc/sheet."""
        click_time = time.monotonic()
        threading.Thread(
            target=self._capture_on_demand_worker,
            args=(int(target_hwnd), int(anchor_x), int(anchor_y), click_time),
            daemon=True,
        ).start()

    def _capture_on_demand_worker(
        self, target_hwnd: int, anchor_x: int, anchor_y: int, click_time: float
    ) -> None:
        # Wait briefly for mouse-up from clicking '译' to finish releasing VK_LBUTTON
        time.sleep(0.045)
        if self._any_mouse_btn_down and not _any_mouse_button_down():
            self._any_mouse_btn_down = False
        if not self._capture_lock.acquire(timeout=0.40):
            return

        t0 = time.monotonic()
        snap: Optional[_ClipboardSnapshot] = None
        cleared = False
        restored = False
        empty_seq = -1
        exe = ""
        cls_name = ""
        try:
            fg = win32gui.GetForegroundWindow()
            if not fg:
                return
            _, fg_pid = win32process.GetWindowThreadProcessId(fg)
            if fg_pid == os.getpid():
                return
            if target_hwnd and fg != target_hwnd:
                # FloatingIcon has WS_EX_NOACTIVATE so fg should still be target_hwnd; abort if user switched apps
                _log.info("lazy_skip fg_changed expected=%d actual=%d", target_hwnd, fg)
                return
            exe = _get_hwnd_exe_name(fg)
            cls_name = win32gui.GetClassName(fg)
            slow_app = exe in SLOW_COPY_EXES

            def user_copied() -> bool:
                return self._last_phys_copy_time >= click_time

            self._suppress_clip_watch_until = time.monotonic() + 1.5
            snap, empty_seq = _snapshot_and_clear_clipboard(retries=10, delay=0.015)
            if snap is None:
                return
            cleared = True

            sent = _send_ctrl_c(
                is_phys_lctrl_down=self._is_phys_lctrl_down,
                slow_app=slow_app,
            )
            changed = bool(sent) and self._wait_clipboard_text_simple(empty_seq, max_wait_s=0.35)
            if not changed and slow_app:
                time.sleep(0.05)
                sent = _send_ctrl_c(
                    is_phys_lctrl_down=self._is_phys_lctrl_down,
                    slow_app=True,
                )
                changed = bool(sent) and self._wait_clipboard_text_simple(empty_seq, max_wait_s=0.28)

            if not changed:
                _log.info("lazy_no_clip_change exe=%s cls=%s sent=%d", exe, cls_name, sent)
                return

            time.sleep(0.020)
            new_text, new_html, captured_seq = _read_clipboard_text_and_html_atomic(retries=10, delay=0.015)
            if snap.has_data:
                if not user_copied():
                    _restore_clipboard(snap, expected_seq=captured_seq, abort_check=user_copied)
                restored = True

            rich_md = html_to_structured_markdown(new_html) if new_html else None
            if rich_md and _html_matches_plain_text(rich_md, new_text):
                cleaned = rich_md
                is_rich = True
            else:
                cleaned = (new_text or "").strip("\r\n")
                is_rich = False

            _log.info(
                "lazy_captured exe=%s cls=%s rich=%s text_len=%d elapsed_ms=%d",
                exe,
                cls_name,
                is_rich,
                len(cleaned),
                int((time.monotonic() - t0) * 1000),
            )
            if cleaned.strip():
                self.lazy_text_captured.emit(cleaned, anchor_x, anchor_y, is_rich)
        finally:
            if cleared and not restored and snap is not None and snap.has_data:
                _restore_clipboard(snap, expected_seq=empty_seq)
            self._suppress_clip_watch_until = time.monotonic() + 0.25
            self._capture_lock.release()

    @staticmethod
    def _wait_clipboard_text_simple(empty_seq: int, max_wait_s: float = 0.35) -> bool:
        deadline = time.monotonic() + max_wait_s
        while time.monotonic() < deadline:
            time.sleep(0.012)
            if _GetClipboardSequenceNumber() != empty_seq and _clipboard_has_text_or_html():
                return True
        return False

