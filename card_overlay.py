"""Click-through transparent on-card HUD overlay rendered directly over detected ARAM augment cards."""

from __future__ import annotations

import ctypes
import queue
import threading
import tkinter as tk
from typing import Any

from window_tracker import is_lol_game_foreground


GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000


def _make_click_through(hwnd: int) -> None:
    """Set Win32 extended window styles so mouse clicks pass through to the game."""
    try:
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(
            hwnd,
            GWL_EXSTYLE,
            ex_style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
        )
    except Exception:
        pass


class HexCardOverlay:
    """Thread-safe manager for 3 floating click-through HUD badges anchored to detected CardBoxes."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        threading.Thread(target=self._run_tk, daemon=True).start()

    def update(
        self,
        recs: list[dict[str, Any]],
        boxes: list[dict[str, int]],
        image_size: tuple[int, int],
        origin: tuple[int, int] = (0, 0),
        bound_to_game: bool = False,
        reroll_advice: dict[str, Any] | None = None,
    ) -> None:
        self._queue.put(("update", (recs, boxes, image_size, origin, bound_to_game, reroll_advice)))

    def hide(self) -> None:
        self._queue.put(("hide", None))

    def stop(self) -> None:
        self._queue.put(("stop", None))

    def _run_tk(self) -> None:
        root = tk.Tk()
        root.withdraw()
        badges: list[tk.Toplevel] = []
        state = {"bound_to_game": False, "hidden_by_focus": False}

        def _clear_badges() -> None:
            for b in badges:
                try:
                    b.destroy()
                except Exception:
                    pass
            badges.clear()
            state["bound_to_game"] = False
            state["hidden_by_focus"] = False

        def _render(
            recs: list[dict[str, Any]],
            boxes: list[dict[str, int]],
            image_size: tuple[int, int],
            origin: tuple[int, int],
            bound_to_game: bool,
            reroll_advice: dict[str, Any] | None,
        ) -> None:
            _clear_badges()
            if not recs or not boxes:
                return

            state["bound_to_game"] = bound_to_game
            img_w, img_h = max(1, image_size[0]), max(1, image_size[1])
            # When bound to a Win32 game client rect, coordinates are already in screen pixels.
            if bound_to_game:
                sx, sy = 1.0, 1.0
            else:
                sx = root.winfo_screenwidth() / img_w
                sy = root.winfo_screenheight() / img_h

            ox, oy = int(origin[0]), int(origin[1])
            box_by_slot = {int(b["slot_index"]): b for b in boxes}
            recommend_reroll = bool((reroll_advice or {}).get("recommend_reroll", False))

            for rec in recs:
                slot = int(rec.get("slot_index", 0))
                box = box_by_slot.get(slot)
                if not box:
                    continue

                is_best = bool(rec.get("is_best", False))
                score = float(rec.get("score", 0.0))
                show_reroll_tag = recommend_reroll or (not is_best and score < 76.0)
                border_color = "#0ac8b9" if is_best else ("#d97706" if show_reroll_tag else "#785a28")
                bg_color = "#061523" if is_best else "#091424"
                accent = "#0ac8b9" if is_best else ("#fbbf24" if show_reroll_tag else "#c8aa6e")

                x1 = ox + int(box["x1"] * sx)
                x2 = ox + int(box["x2"] * sx)
                y1 = oy + int(box["y1"] * sy)
                card_w = max(215, min(310, x2 - x1))
                badge_w = card_w
                badge_h = 56
                pos_x = x1 + max(0, ((x2 - x1) - badge_w) // 2)
                pos_y = max(6, y1 - badge_h - 6)

                win = tk.Toplevel(root)
                win.overrideredirect(True)
                win.attributes("-topmost", True)
                win.attributes("-alpha", 0.90)
                win.configure(bg=border_color)
                win.geometry(f"{badge_w}x{badge_h}+{pos_x}+{pos_y}")

                inner = tk.Frame(win, bg=bg_color, padx=8, pady=4)
                inner.pack(fill="both", expand=True, padx=1, pady=1)

                tier = rec.get("tier", 3)
                prefix = "★ 推荐首选 · " if is_best else ("↻ 建议重掷 · " if show_reroll_tag else "")
                top_text = f"{prefix}T{tier} · {score:.1f}分"
                tk.Label(
                    inner,
                    text=top_text,
                    fg=accent,
                    bg=bg_color,
                    font=("Microsoft YaHei UI", 10, "bold"),
                    anchor="w",
                ).pack(fill="x")

                hw = rec.get("hero_win_rate")
                hw_str = f"{hw * 100:.1f}%" if hw is not None else "-"
                shift = float(rec.get("stage_shift", 0.0)) * 100.0
                matchup = float(rec.get("matchup_delta", 0.0)) * 100.0
                sub_text = f"胜率 {hw_str}  |  阶段 {shift:+.1f}%  |  克制 {matchup:+.1f}%"
                tk.Label(
                    inner,
                    text=sub_text,
                    fg="#f0e6d2",
                    bg=bg_color,
                    font=("Microsoft YaHei UI", 8),
                    anchor="w",
                ).pack(fill="x")

                win.update_idletasks()
                _make_click_through(win.winfo_id())
                badges.append(win)

        def _sync_focus_visibility() -> None:
            if not badges or not state["bound_to_game"]:
                return
            fg = is_lol_game_foreground()
            if not fg and not state["hidden_by_focus"]:
                for b in badges:
                    try:
                        b.withdraw()
                    except Exception:
                        pass
                state["hidden_by_focus"] = True
            elif fg and state["hidden_by_focus"]:
                for b in badges:
                    try:
                        b.deiconify()
                    except Exception:
                        pass
                state["hidden_by_focus"] = False

        def _poll() -> None:
            try:
                while True:
                    action, payload = self._queue.get_nowait()
                    if action == "stop":
                        _clear_badges()
                        root.destroy()
                        return
                    if action == "hide":
                        _clear_badges()
                    elif action == "update":
                        _render(*payload)
            except queue.Empty:
                pass
            _sync_focus_visibility()
            root.after(80, _poll)

        root.after(80, _poll)
        root.mainloop()
