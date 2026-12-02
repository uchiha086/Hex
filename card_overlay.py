"""Click-through transparent on-card HUD overlay rendered directly over detected ARAM augment cards."""

from __future__ import annotations

import ctypes
import queue
import threading
import tkinter as tk
from typing import Any

from window_tracker import get_lol_client_rect, is_lol_client_or_hexbox_foreground, is_lol_game_foreground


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
        self._alpha = 0.90

    def set_alpha(self, alpha: float) -> None:
        self._alpha = max(0.4, min(1.0, float(alpha)))
        self._queue.put(("alpha", self._alpha))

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

    def update_champ_select(
        self,
        team_items: list[dict[str, Any]],
        bench_items: list[dict[str, Any]],
    ) -> None:
        self._queue.put(("champ_select", (team_items, bench_items)))

    def hide_champ_select(self) -> None:
        self._queue.put(("hide_champ_select", None))

    def show_scout_popup(self, data: dict[str, Any]) -> None:
        self._queue.put(("scout_popup", data))

    def hide_scout_popup(self) -> None:
        self._queue.put(("hide_scout_popup", None))

    def stop(self) -> None:
        self._queue.put(("stop", None))

    def _run_tk(self) -> None:
        root = tk.Tk()
        root.withdraw()
        badges: list[tk.Toplevel] = []
        cs_badges: list[tk.Toplevel] = []
        scout_win_ref: list[tk.Toplevel | None] = [None]
        state: dict[str, Any] = {
            "bound_to_game": False,
            "hidden_by_focus": False,
            "cs_hidden_by_focus": False,
            "cs_sig": None,
        }

        def _clear_scout_popup() -> None:
            w = scout_win_ref[0]
            if w is not None:
                try:
                    w.destroy()
                except Exception:
                    pass
                scout_win_ref[0] = None

        def _clear_badges() -> None:
            for b in badges:
                try:
                    b.destroy()
                except Exception:
                    pass
            badges.clear()
            state["bound_to_game"] = False
            state["hidden_by_focus"] = False

        def _clear_cs_badges() -> None:
            for b in cs_badges:
                try:
                    b.destroy()
                except Exception:
                    pass
            cs_badges.clear()
            state["cs_hidden_by_focus"] = False
            state["cs_sig"] = None

        def _wr_color(wr: float | None) -> tuple[str, str]:
            if wr is None:
                return "#785a28", "#a09b8c"
            if wr >= 0.52:
                return "#0ac8b9", "#0ac8b9"
            if wr >= 0.49:
                return "#c8aa6e", "#f0e6d2"
            return "#e84057", "#fb7185"

        def _spawn_pill(x: int, y: int, w: int, h: int, text: str, border: str, fg: str) -> tk.Toplevel:
            win = tk.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.attributes("-alpha", 0.90)
            win.configure(bg=border)
            win.geometry(f"{w}x{h}+{x}+{y}")
            inner = tk.Frame(win, bg="#061221", padx=4, pady=1)
            inner.pack(fill="both", expand=True, padx=1, pady=1)
            tk.Label(
                inner,
                text=text,
                fg=fg,
                bg="#061221",
                font=("Microsoft YaHei UI", 8, "bold"),
                anchor="center",
            ).pack(fill="both", expand=True)
            win.update()
            top_hwnd = int(win.frame(), 16) if win.frame() and win.frame() != "0x0" else win.winfo_id()
            _make_click_through(top_hwnd)
            return win

        def _render_champ_select(team_items: list[dict[str, Any]], bench_items: list[dict[str, Any]]) -> None:
            if not team_items and not bench_items:
                _clear_cs_badges()
                return
            rect = get_lol_client_rect()
            if rect is None:
                _clear_cs_badges()
                return

            sig = (
                rect.left,
                rect.top,
                rect.width,
                rect.height,
                tuple((t.get("slot_index"), t.get("hero_name"), t.get("win_rate")) for t in team_items),
                tuple((b.get("hero_name"), b.get("win_rate")) for b in bench_items),
            )
            if sig == state["cs_sig"]:
                return

            _clear_cs_badges()
            state["cs_sig"] = sig

            # DPI-safe coordinate mapping from Win32 physical pixels to Tkinter screen coordinates
            try:
                phys_w = ctypes.windll.user32.GetSystemMetrics(0)
                phys_h = ctypes.windll.user32.GetSystemMetrics(1)
                dpi_sx = root.winfo_screenwidth() / max(1, phys_w)
                dpi_sy = root.winfo_screenheight() / max(1, phys_h)
            except Exception:
                dpi_sx, dpi_sy = 1.0, 1.0

            left = int(rect.left * dpi_sx)
            top = int(rect.top * dpi_sy)
            w = int(rect.width * dpi_sx)
            h = int(rect.height * dpi_sy)
            screen_h = root.winfo_screenheight()

            # Place ChampSelect HUD bar OUTSIDE the client window (above or below) so it NEVER covers hero picks.
            stage_w = int(w * 0.824)
            bar_w = max(540, min(stage_w - 24, 920))
            bar_h = 56
            px = left + max(8, (stage_w - bar_w) // 2)
            if top >= bar_h + 6:
                py = top - bar_h - 4
            elif top + h + bar_h + 6 <= screen_h:
                py = top + h + 4
            else:
                # Fallback if client fills entire screen height: tuck at bottom-center footer away from bench/picks.
                py = max(4, top + h - bar_h - 6)

            win = tk.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.attributes("-alpha", self._alpha)
            win.configure(bg="#c8aa6e")
            win.geometry(f"{bar_w}x{bar_h}+{px}+{py}")

            inner = tk.Frame(win, bg="#050f1c", padx=10, pady=4)
            inner.pack(fill="both", expand=True, padx=1, pady=1)

            # Row 1: Bench Champions (released pool) sorted by win rate descending
            bench_sorted = sorted(
                [b for b in bench_items if b.get("hero_name")],
                key=lambda x: x["win_rate"] if x.get("win_rate") is not None else -1.0,
                reverse=True,
            )
            row1 = tk.Frame(inner, bg="#050f1c")
            row1.pack(fill="x", anchor="w")
            tk.Label(
                row1,
                text="备选池胜率: ",
                fg="#c8aa6e",
                bg="#050f1c",
                font=("Microsoft YaHei UI", 8, "bold"),
            ).pack(side="left")
            if bench_sorted:
                for idx, b in enumerate(bench_sorted[:8]):
                    wr = b.get("win_rate")
                    wr_txt = f"{wr * 100:.1f}%" if wr is not None else "-"
                    _, fg = ("#0ac8b9", "#0ac8b9") if idx == 0 and wr is not None else _wr_color(wr)
                    prefix = "★" if idx == 0 else ""
                    tk.Label(
                        row1,
                        text=f"{prefix}{b['hero_name']} {wr_txt}",
                        fg=fg,
                        bg="#0a192c",
                        font=("Microsoft YaHei UI", 8, "bold" if idx == 0 else "normal"),
                        padx=5,
                        pady=1,
                    ).pack(side="left", padx=2)
            else:
                tk.Label(
                    row1,
                    text="暂无备选英雄（队友放出英雄后将自动显示胜率排行）",
                    fg="#8b949e",
                    bg="#050f1c",
                    font=("Microsoft YaHei UI", 8),
                ).pack(side="left")

            # Row 2: My Team (5 teammates) win rates
            row2 = tk.Frame(inner, bg="#050f1c")
            row2.pack(fill="x", anchor="w", pady=(3, 0))
            tk.Label(
                row2,
                text="己方阵容: ",
                fg="#c8aa6e",
                bg="#050f1c",
                font=("Microsoft YaHei UI", 8, "bold"),
            ).pack(side="left")
            valid_team = [t for t in team_items if t.get("hero_name")]
            if valid_team:
                for t in valid_team[:5]:
                    wr = t.get("win_rate")
                    wr_txt = f"{wr * 100:.1f}%" if wr is not None else "-"
                    _, fg = _wr_color(wr)
                    mark = "★我:" if t.get("is_local") else ""
                    rank_txt = f"#{t['rank']}" if t.get("rank") else ""
                    tk.Label(
                        row2,
                        text=f"{mark}{t['hero_name']} {wr_txt} {rank_txt}".strip(),
                        fg=fg,
                        bg="#081424",
                        font=("Microsoft YaHei UI", 8, "bold" if t.get("is_local") else "normal"),
                        padx=5,
                        pady=1,
                    ).pack(side="left", padx=2)
            else:
                tk.Label(
                    row2,
                    text="读取己方英雄中...",
                    fg="#8b949e",
                    bg="#050f1c",
                    font=("Microsoft YaHei UI", 8),
                ).pack(side="left")

            win.update()
            top_hwnd = int(win.frame(), 16) if win.frame() and win.frame() != "0x0" else win.winfo_id()
            _make_click_through(top_hwnd)
            cs_badges.append(win)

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
                card_w = max(185, min(310, x2 - x1))
                syn_note = str(rec.get("synergy_note") or "")
                badge_w = card_w
                badge_h = 70 if syn_note else 54
                pos_x = x1 + max(0, ((x2 - x1) - badge_w) // 2)
                # Place badge just above the OCR title/card box so subsequent screenshots never occlude the title.
                pos_y = (y1 - badge_h - 6) if y1 >= oy + badge_h + 10 else max(6, y1 + 4)

                win = tk.Toplevel(root)
                win.overrideredirect(True)
                win.attributes("-topmost", True)
                win.attributes("-alpha", self._alpha)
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
                sub_text = f"胜率 {hw_str}  |  本轮收益 {shift:+.1f}%  |  克制敌方 {matchup:+.1f}%"
                tk.Label(
                    inner,
                    text=sub_text,
                    fg="#f0e6d2",
                    bg=bg_color,
                    font=("Microsoft YaHei UI", 8),
                    anchor="w",
                ).pack(fill="x")

                if syn_note:
                    tk.Label(
                        inner,
                        text=syn_note,
                        fg="#5eead4",
                        bg=bg_color,
                        font=("Microsoft YaHei UI", 8, "bold"),
                        anchor="w",
                    ).pack(fill="x")

                win.update()
                top_hwnd = int(win.frame(), 16) if win.frame() and win.frame() != "0x0" else win.winfo_id()
                _make_click_through(top_hwnd)
                badges.append(win)

        def _sync_focus_visibility() -> None:
            if badges and state["bound_to_game"]:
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

            if cs_badges:
                cs_fg = is_lol_client_or_hexbox_foreground()
                if not cs_fg and not state["cs_hidden_by_focus"]:
                    for b in cs_badges:
                        try:
                            b.withdraw()
                        except Exception:
                            pass
                    state["cs_hidden_by_focus"] = True
                elif cs_fg and state["cs_hidden_by_focus"]:
                    for b in cs_badges:
                        try:
                            b.deiconify()
                        except Exception:
                            pass
                    state["cs_hidden_by_focus"] = False

        def _render_scout_popup(data: dict[str, Any]) -> None:
            _clear_scout_popup()
            allies = data.get("allies") or []
            enemies = data.get("enemies") or []
            if not allies and not enemies:
                return

            has_both = bool(allies and enemies)
            win_w = 720 if has_both else 380
            rows = max(len(allies), len(enemies), 1)
            win_h = 84 + rows * 52
            sw = root.winfo_screenwidth()
            px = max(12, (sw - win_w) // 2)
            py = 36

            win = tk.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.attributes("-alpha", 0.94)
            win.configure(bg="#c8aa6e")
            win.geometry(f"{win_w}x{win_h}+{px}+{py}")

            outer = tk.Frame(win, bg="#040d19")
            outer.pack(fill="both", expand=True, padx=1, pady=1)

            # Draggable Hextech titlebar with manual Close button
            header = tk.Frame(outer, bg="#09182b", padx=10, pady=6)
            header.pack(fill="x")
            drag_pos = {"x": 0, "y": 0}

            def _start_drag(e: tk.Event) -> None:
                drag_pos["x"] = e.x
                drag_pos["y"] = e.y

            def _on_drag(e: tk.Event) -> None:
                nx = win.winfo_x() + (e.x - drag_pos["x"])
                ny = win.winfo_y() + (e.y - drag_pos["y"])
                win.geometry(f"+{nx}+{ny}")

            header.bind("<Button-1>", _start_drag)
            header.bind("<B1-Motion>", _on_drag)

            ally_avg = data.get("ally_avg_mmr", 0)
            enemy_avg = data.get("enemy_avg_mmr", 0)
            title_txt = (
                f"HEXBOX · 本局全员战绩与隐藏分   我方均分 {ally_avg}  VS  敌方均分 {enemy_avg}"
                if has_both
                else f"HEXBOX · 选人阶段己方战绩与隐藏分   我方均分 {ally_avg}"
            )
            title_lbl = tk.Label(
                header,
                text=title_txt,
                fg="#f0e6d2",
                bg="#09182b",
                font=("Microsoft YaHei UI", 9, "bold"),
            )
            title_lbl.pack(side="left")
            title_lbl.bind("<Button-1>", _start_drag)
            title_lbl.bind("<B1-Motion>", _on_drag)

            close_btn = tk.Button(
                header,
                text="✕ 关闭",
                command=_clear_scout_popup,
                fg="#f0e6d2",
                bg="#1a273b",
                activebackground="#e84057",
                activeforeground="#ffffff",
                relief="flat",
                font=("Microsoft YaHei UI", 8, "bold"),
                padx=8,
                pady=1,
                cursor="hand2",
            )
            close_btn.pack(side="right")

            body = tk.Frame(outer, bg="#040d19", padx=8, pady=6)
            body.pack(fill="both", expand=True)

            def _build_col(parent: tk.Widget, col_title: str, col_color: str, players: list[dict[str, Any]]) -> None:
                col = tk.Frame(parent, bg="#040d19")
                col.pack(side="left", fill="both", expand=True, padx=4)
                tk.Label(
                    col,
                    text=col_title,
                    fg=col_color,
                    bg="#040d19",
                    font=("Microsoft YaHei UI", 9, "bold"),
                    anchor="w",
                ).pack(fill="x", pady=(0, 4))

                for p in players[:5]:
                    is_local = bool(p.get("is_local", False))
                    card_bg = "#0a1f33" if is_local else "#081424"
                    card_bd = "#0ac8b9" if is_local else "#3c3220"
                    card = tk.Frame(col, bg=card_bd)
                    card.pack(fill="x", pady=2)
                    inner = tk.Frame(card, bg=card_bg, padx=7, pady=4)
                    inner.pack(fill="both", expand=True, padx=1, pady=1)

                    top_row = tk.Frame(inner, bg=card_bg)
                    top_row.pack(fill="x")
                    mark = "★ " if is_local else ""
                    tk.Label(
                        top_row,
                        text=f"{mark}{p.get('hero_name', '-')} · {p.get('summoner_name', '-')}",
                        fg="#f0e6d2",
                        bg=card_bg,
                        font=("Microsoft YaHei UI", 8, "bold"),
                    ).pack(side="left")

                    if p.get("premade_group"):
                        tk.Label(
                            top_row,
                            text=f" {p['premade_group']} ",
                            fg="#f0abfc",
                            bg="#3b1647",
                            font=("Microsoft YaHei UI", 7, "bold"),
                        ).pack(side="left", padx=4)

                    mmr = p.get("estimated_mmr", 1250)
                    rank_lbl = p.get("rank_label", "未定级")
                    tk.Label(
                        top_row,
                        text=f"{mmr} ({rank_lbl})",
                        fg="#c8aa6e",
                        bg=card_bg,
                        font=("Microsoft YaHei UI", 8, "bold"),
                    ).pack(side="right")

                    bot_row = tk.Frame(inner, bg=card_bg)
                    bot_row.pack(fill="x", pady=(2, 0))
                    wr = p.get("win_rate")
                    wr_str = f"{wr * 100:.0f}% ({p.get('wins', 0)}胜{p.get('losses', 0)}负)" if wr is not None else "无战绩"
                    wr_fg = "#0ac8b9" if (wr or 0) >= 0.55 else ("#fb7185" if (wr or 0.5) < 0.45 else "#a09b8c")
                    tag = p.get("strength_tag", "中等马")
                    streak = f"  {p['streak_text']}" if p.get("streak_text") else ""
                    tk.Label(
                        bot_row,
                        text=f"[{tag}]  胜率 {wr_str}  KDA {p.get('kda_text', '-')}{streak}",
                        fg=wr_fg,
                        bg=card_bg,
                        font=("Microsoft YaHei UI", 8),
                        anchor="w",
                    ).pack(fill="x")

            if allies:
                _build_col(body, f"我方阵容 ({len(allies)}人)", "#0ac8b9", allies)
            if enemies:
                _build_col(body, f"敌方阵容 ({len(enemies)}人)", "#fb7185", enemies)

            win.update()
            scout_win_ref[0] = win

        def _poll() -> None:
            try:
                while True:
                    action, payload = self._queue.get_nowait()
                    if action == "stop":
                        _clear_badges()
                        _clear_cs_badges()
                        _clear_scout_popup()
                        root.destroy()
                        return
                    if action == "hide":
                        _clear_badges()
                    elif action == "hide_champ_select":
                        _clear_cs_badges()
                    elif action == "hide_scout_popup":
                        _clear_scout_popup()
                    elif action == "update":
                        _render(*payload)
                    elif action == "champ_select":
                        _render_champ_select(*payload)
                    elif action == "scout_popup":
                        _render_scout_popup(payload)
                    elif action == "alpha":
                        for b in badges + cs_badges:
                            try:
                                b.attributes("-alpha", float(payload))
                            except Exception:
                                pass
            except queue.Empty:
                pass
            _sync_focus_visibility()
            root.after(80, _poll)

        root.after(80, _poll)
        root.mainloop()
