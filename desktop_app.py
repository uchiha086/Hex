"""Native WebView2 desktop shell (pywebview) with global hotkeys (F8/F9) for HexBox Web UI."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import queue
import threading
import time
import urllib.request

import webview
from card_overlay import HexCardOverlay
from ocr_engine import capture_game_or_fullscreen

from web_server import STATE, start_background_server, stop_background_watcher


FULL_WIDTH = 980
FULL_HEIGHT = 640
MINI_WIDTH = 280
MINI_HEIGHT = 42

WM_HOTKEY = 0x0312
VK_F8 = 0x77
VK_F9 = 0x78


class DesktopBridge:
    """JS-to-Python bridge exposed to the WebView frontend.

    All window mutations are dispatched asynchronously via a dedicated queue
    so js_api calls return immediately and never deadlock WinForms/WebView2.
    """

    def __init__(self) -> None:
        self._window: webview.Window | None = None
        self._is_mini = False
        self._is_maximized = False
        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()

    def _enqueue(self, action: str, payload: object = None) -> None:
        self._ui_queue.put((action, payload))

    def set_mini(self, mini: bool) -> None:
        self._enqueue("set_mini", bool(mini))

    def minimize_app(self) -> None:
        self._enqueue("minimize", None)

    def toggle_maximize(self) -> None:
        self._enqueue("toggle_maximize", None)

    def close_app(self) -> None:
        stop_background_watcher()
        self._enqueue("close", None)

    def _apply_mini(self, mini: bool) -> None:
        if not self._window or self._is_mini == mini:
            return
        self._is_mini = mini
        if mini:
            self._window.resize(MINI_WIDTH, MINI_HEIGHT)
        else:
            self._window.resize(FULL_WIDTH, FULL_HEIGHT)
            self._window.show()
            self._window.restore()

    def _eval_popup_state(self, expand: bool) -> None:
        if not self._window:
            return
        try:
            self._window.evaluate_js(f"window.setPopupState && window.setPopupState({str(expand).lower()});")
        except Exception:
            pass

    def _start_ui_dispatcher(self) -> None:
        def _loop() -> None:
            while True:
                action, payload = self._ui_queue.get()
                if action == "stop":
                    break
                try:
                    if action == "set_mini":
                        self._apply_mini(bool(payload))
                    elif action == "popup":
                        expand = bool(payload)
                        self._apply_mini(not expand)
                        self._eval_popup_state(expand)
                    elif action == "hotkey_toggle":
                        target_expand = self._is_mini
                        self._apply_mini(not target_expand)
                        self._eval_popup_state(target_expand)
                    elif action == "minimize":
                        if self._window:
                            self._window.minimize()
                    elif action == "toggle_maximize":
                        if self._window:
                            if self._is_maximized:
                                self._window.restore()
                                self._is_maximized = False
                            else:
                                self._window.maximize()
                                self._is_maximized = True
                    elif action == "close":
                        # Yield briefly so the pending js_api call returns to WebView2 first.
                        time.sleep(0.05)
                        if self._window:
                            self._window.destroy()
                        break
                except Exception:
                    pass

        threading.Thread(target=_loop, daemon=True).start()


def _wait_server(url: str, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5):
                return
        except Exception:
            time.sleep(0.1)


def _run_hotkey_scan() -> None:
    with STATE.lock:
        if STATE.busy:
            return
        STATE.busy = True
    try:
        img, origin, bound_to_game = capture_game_or_fullscreen()
        STATE.run_ocr_on_image(
            img,
            min_confidence=45.0,
            title_crop_only=False,
            auto_popup=True,
            origin=origin,
            bound_to_game=bound_to_game,
        )
    except Exception:
        pass
    finally:
        with STATE.lock:
            STATE.busy = False


def _start_global_hotkeys(bridge: DesktopBridge) -> None:
    """Register F8 (toggle mini/expand) and F9 (instant scan) using Windows RegisterHotKey."""
    def hotkey_loop() -> None:
        user32 = ctypes.windll.user32
        user32.RegisterHotKey(None, 1, 0, VK_F8)
        user32.RegisterHotKey(None, 2, 0, VK_F9)
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                if msg.message == WM_HOTKEY:
                    if msg.wParam == 1:
                        bridge._enqueue("hotkey_toggle", None)
                    elif msg.wParam == 2:
                        threading.Thread(target=_run_hotkey_scan, daemon=True).start()
        finally:
            user32.UnregisterHotKey(None, 1)
            user32.UnregisterHotKey(None, 2)

    threading.Thread(target=hotkey_loop, daemon=True).start()


def main() -> None:
    port = 18923
    start_background_server(port=port)
    _wait_server(f"http://127.0.0.1:{port}/api/state")

    bridge = DesktopBridge()
    window = webview.create_window(
        "HexBox · 海克斯助手",
        f"http://127.0.0.1:{port}/",
        width=FULL_WIDTH,
        height=FULL_HEIGHT,
        min_size=(680, 480),
        x=50,
        y=50,
        frameless=True,
        resizable=True,
        on_top=True,
        easy_drag=False,
        js_api=bridge,
    )
    bridge._window = window
    bridge._start_ui_dispatcher()

    def on_popup_signal(expand: bool) -> None:
        bridge._enqueue("popup", expand)

    overlay = HexCardOverlay()
    overlay.set_alpha(STATE.overlay_alpha)
    overlay.start()
    STATE.overlay_callback = overlay.update
    STATE.champ_select_overlay_callback = overlay.update_champ_select
    STATE.scout_popup_callback = overlay.show_scout_popup
    STATE.alpha_callback = overlay.set_alpha
    STATE.popup_callback = on_popup_signal

    # Optional system tray icon if pystray is available
    tray_icon = None
    try:
        import pystray
        from PIL import Image, ImageDraw

        img = Image.new("RGBA", (32, 32), (1, 10, 19, 255))
        draw = ImageDraw.Draw(img)
        draw.polygon([(16, 2), (29, 9), (29, 23), (16, 30), (3, 23), (3, 9)], outline=(200, 170, 110, 255), fill=(10, 200, 185, 80))

        def _toggle_show(_icon=None, _item=None):
            bridge._enqueue("hotkey_toggle", None)

        def _quit(_icon=None, _item=None):
            bridge.close_app()

        menu = pystray.Menu(
            pystray.MenuItem("显隐主窗口 (F8)", _toggle_show, default=True),
            pystray.MenuItem("退出 HexBox", _quit),
        )
        tray_icon = pystray.Icon("HexBox", img, "HexBox · 海克斯助手", menu)
        threading.Thread(target=tray_icon.run, daemon=True).start()
    except Exception:
        tray_icon = None

    _start_global_hotkeys(bridge)
    try:
        webview.start(gui="edgechromium")
    finally:
        if tray_icon is not None:
            try:
                tray_icon.stop()
            except Exception:
                pass
        stop_background_watcher()
        overlay.stop()
        bridge._enqueue("stop", None)


if __name__ == "__main__":
    main()
