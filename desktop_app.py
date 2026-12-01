"""Native WebView2 desktop shell (pywebview) for the HexBox Web UI."""

from __future__ import annotations

import time
import urllib.request

import webview

from web_server import STATE, start_background_server, stop_background_watcher


FULL_WIDTH = 560
FULL_HEIGHT = 720
MINI_WIDTH = 270
MINI_HEIGHT = 42


class DesktopBridge:
    """JS-to-Python bridge exposed to the WebView frontend."""

    def __init__(self) -> None:
        self.window: webview.Window | None = None

    def set_mini(self, mini: bool) -> None:
        if not self.window:
            return
        if mini:
            self.window.resize(MINI_WIDTH, MINI_HEIGHT)
        else:
            self.window.resize(FULL_WIDTH, FULL_HEIGHT)
            self.window.show()
            self.window.restore()

    def close_app(self) -> None:
        stop_background_watcher()
        if self.window:
            self.window.destroy()


def _wait_server(url: str, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5):
                return
        except Exception:
            time.sleep(0.1)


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
        x=50,
        y=50,
        frameless=True,
        on_top=True,
        easy_drag=False,
        js_api=bridge,
    )
    bridge.window = window

    def on_popup_signal(expand: bool) -> None:
        bridge.set_mini(not expand)
        try:
            window.evaluate_js(f"window.setPopupState && window.setPopupState({str(expand).lower()});")
        except Exception:
            pass

    STATE.popup_callback = on_popup_signal
    try:
        webview.start(gui="edgechromium")
    finally:
        stop_background_watcher()


if __name__ == "__main__":
    main()
