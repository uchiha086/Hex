"""Win32 game window tracking (HWND client rect & foreground detection) for League of Legends."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass


LOL_GAME_WINDOW_TITLE = "League of Legends (TM) Client"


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
    """Return True if the League of Legends game window is currently the active foreground window."""
    hwnd = find_lol_game_hwnd()
    if not hwnd:
        return False
    try:
        fg = int(ctypes.windll.user32.GetForegroundWindow())
        return fg == hwnd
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
