"""Win32 game window tracking (HWND client rect & foreground detection) for League of Legends."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass


LOL_GAME_WINDOW_TITLE = "League of Legends (TM) Client"
LOL_CLIENT_WINDOW_TITLES = ("英雄联盟", "League of Legends")
LOL_CLIENT_WINDOW_CLASS = "RCLIENT"


@dataclass
class WindowRect:
    """Client area rectangle in virtual screen coordinates."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def find_lol_game_hwnd() -> int:
    """Return HWND of the running League of Legends game window, or 0 if not found."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, LOL_GAME_WINDOW_TITLE)
        if hwnd and user32.IsWindowVisible(hwnd):
            return int(hwnd)
    except Exception:
        pass
    return 0


def is_lol_game_foreground() -> bool:
    """Return True if the League of Legends game window (or HexBox) is currently foreground."""
    hwnd = find_lol_game_hwnd()
    if not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        fg = int(user32.GetForegroundWindow())
        if fg == hwnd:
            return True
        buf = ctypes.create_unicode_buffer(128)
        user32.GetWindowTextW(fg, buf, 128)
        return buf.value.startswith("HexBox")
    except Exception:
        return False


def get_lol_game_client_rect() -> WindowRect | None:
    """Return the League of Legends game client area in screen coordinates, or None if not running."""
    hwnd = find_lol_game_hwnd()
    if not hwnd:
        return None
    try:
        user32 = ctypes.windll.user32
        rect = wintypes.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return None
        tl = _POINT(rect.left, rect.top)
        br = _POINT(rect.right, rect.bottom)
        if not user32.ClientToScreen(hwnd, ctypes.byref(tl)):
            return None
        if not user32.ClientToScreen(hwnd, ctypes.byref(br)):
            return None
        w = br.x - tl.x
        h = br.y - tl.y
        if w < 320 or h < 240:
            return None
        return WindowRect(left=int(tl.x), top=int(tl.y), right=int(br.x), bottom=int(br.y))
    except Exception:
        return None


def find_lol_client_hwnd() -> int:
    """Return HWND of the running League of Legends LCU Client window (CN/Global), or 0."""
    try:
        user32 = ctypes.windll.user32
        candidates = [user32.FindWindowW(LOL_CLIENT_WINDOW_CLASS, None)]
        for title in LOL_CLIENT_WINDOW_TITLES:
            candidates.append(user32.FindWindowW(LOL_CLIENT_WINDOW_CLASS, title))
            candidates.append(user32.FindWindowW(None, title))
        for hwnd in candidates:
            if hwnd and user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
                return int(hwnd)
    except Exception:
        pass
    return 0


def is_lol_client_or_hexbox_foreground() -> bool:
    """Return True if the League Client or HexBox overlay is currently the foreground window."""
    hwnd = find_lol_client_hwnd()
    if not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        fg = int(user32.GetForegroundWindow())
        if fg == hwnd:
            return True
        buf = ctypes.create_unicode_buffer(128)
        user32.GetWindowTextW(fg, buf, 128)
        return buf.value.startswith("HexBox")
    except Exception:
        return False


def is_lol_client_foreground() -> bool:
    """Return True if the League of Legends LCU Client window is currently foreground."""
    hwnd = find_lol_client_hwnd()
    if not hwnd:
        return False
    try:
        return int(ctypes.windll.user32.GetForegroundWindow()) == hwnd
    except Exception:
        return False


def get_lol_client_rect() -> WindowRect | None:
    """Return the League of Legends LCU Client area in screen coordinates, or None if not running."""
    hwnd = find_lol_client_hwnd()
    if not hwnd:
        return None
    try:
        user32 = ctypes.windll.user32
        rect = wintypes.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return None
        tl = _POINT(rect.left, rect.top)
        br = _POINT(rect.right, rect.bottom)
        if not user32.ClientToScreen(hwnd, ctypes.byref(tl)):
            return None
        if not user32.ClientToScreen(hwnd, ctypes.byref(br)):
            return None
        w = br.x - tl.x
        h = br.y - tl.y
        if w < 640 or h < 360:
            return None
        return WindowRect(left=int(tl.x), top=int(tl.y), right=int(br.x), bottom=int(br.y))
    except Exception:
        return None
