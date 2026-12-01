"""HexBox-style auto-watching, auto-popup floating overlay for ARAM."""

from __future__ import annotations

import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, ttk

from PIL import Image

from data_loader import load_dataset
from generate_test_shot import create_mock_screenshot
from lcu_client import fetch_live_game_state, infer_stage_from_level
from ocr_engine import AugmentOcrEngine, capture_fullscreen
from recommender import (
    COMP_LABELS,
    AugmentRecommendation,
    classify_enemy_comp,
    evaluate_postgame_benchmark,
    get_hero_guide,
    score_augments,
)


BG_DARK = "#0B1120"
BG_CARD = "#162032"
BG_BEST = "#133529"
FG_TEXT = "#F8FAFC"
FG_MUTED = "#94A3B8"
ACCENT_GOLD = "#F59E0B"
ACCENT_GREEN = "#10B981"
BORDER_GOLD = "#B45309"


class HexDemoApp:
    """Frameless draggable topmost overlay with auto-watch, auto-popup, matchup, and benchmarks."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("HexBox Demo")
        self.root.overrideredirect(True)
        self.root.geometry("580x690+50+50")
        self.root.configure(bg=BG_DARK, highlightbackground=BORDER_GOLD, highlightthickness=1)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.94)

        self.dataset = load_dataset()
        self.ocr_engine: AugmentOcrEngine | None = None
        self.busy = False
        self.stop_event = threading.Event()
        self.is_mini = False
        self.last_signature: tuple[str, ...] | None = None
        self.miss_streak = 0
        self.drag_offset = (0, 0)
        self.current_hero_url: str | None = None

        default_hero = "寒冰射手" if "寒冰射手" in self.dataset.champions else (
            self.dataset.champion_names[0] if self.dataset.champion_names else "未知英雄"
        )
        self.hero_var = tk.StringVar(value=default_hero)
        self.stage_var = tk.IntVar(value=1)
        self.comp_var = tk.StringVar(value="balanced")
        self.auto_watch_var = tk.BooleanVar(value=True)
        self.auto_collapse_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value=f"自动监听中 · 数据包 v{self.dataset.patch}")

        self._build_ui()
        self._refresh_hero_guide()
        self._start_auto_watcher()

    def _build_ui(self) -> None:
        self.title_bar = tk.Frame(self.root, bg="#080D1A", padx=10, pady=7)
        self.title_bar.pack(fill="x")
        self.title_bar.bind("<Button-1>", self._start_drag)
        self.title_bar.bind("<B1-Motion>", self._on_drag)

        self.title_label = tk.Label(
            self.title_bar,
            text="● HEXBOX · 自动识别",
            fg=ACCENT_GOLD,
            bg="#080D1A",
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        self.title_label.pack(side="left")
        self.title_label.bind("<Button-1>", self._start_drag)
        self.title_label.bind("<B1-Motion>", self._on_drag)

        tk.Button(
            self.title_bar,
            text="✕",
            command=self._on_close,
            bg="#080D1A",
            fg=FG_MUTED,
            relief="flat",
            padx=6,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="right")

        self.toggle_btn = tk.Button(
            self.title_bar,
            text="收起",
            command=self._toggle_mini_mode,
            bg="#1E293B",
            fg=FG_TEXT,
            relief="flat",
            padx=8,
            font=("Microsoft YaHei UI", 8),
        )
        self.toggle_btn.pack(side="right", padx=(0, 6))

        self.body = tk.Frame(self.root, bg=BG_DARK)
        self.body.pack(fill="both", expand=True)

        controls = tk.Frame(self.body, bg=BG_CARD, padx=12, pady=10)
        controls.pack(fill="x", padx=10, pady=(8, 6))

        row1 = tk.Frame(controls, bg=BG_CARD)
        row1.pack(fill="x", pady=(0, 6))

        tk.Label(row1, text="英雄:", fg=FG_TEXT, bg=BG_CARD, font=("Microsoft YaHei UI", 9)).pack(side="left")
        hero_box = ttk.Combobox(
            row1,
            textvariable=self.hero_var,
            values=self.dataset.champion_names,
            width=13,
        )
        hero_box.pack(side="left", padx=(4, 10))
        hero_box.bind("<<ComboboxSelected>>", lambda _e: self._refresh_hero_guide())

        tk.Label(row1, text="阶段:", fg=FG_TEXT, bg=BG_CARD, font=("Microsoft YaHei UI", 9)).pack(side="left")
        for stage in (1, 2, 3, 4):
            tk.Radiobutton(
                row1,
                text=f"S{stage}",
                variable=self.stage_var,
                value=stage,
                fg=FG_TEXT,
                bg=BG_CARD,
                selectcolor=BG_DARK,
                activebackground=BG_CARD,
                activeforeground=FG_TEXT,
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left", padx=1)

        row_comp = tk.Frame(controls, bg=BG_CARD)
        row_comp.pack(fill="x", pady=(0, 6))
        tk.Label(row_comp, text="敌方阵容:", fg=FG_TEXT, bg=BG_CARD, font=("Microsoft YaHei UI", 9)).pack(side="left")
        for key, label in COMP_LABELS.items():
            tk.Radiobutton(
                row_comp,
                text=label,
                variable=self.comp_var,
                value=key,
                fg=FG_TEXT,
                bg=BG_CARD,
                selectcolor=BG_DARK,
                activebackground=BG_CARD,
                activeforeground=FG_TEXT,
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left", padx=4)

        row2 = tk.Frame(controls, bg=BG_CARD)
        row2.pack(fill="x", pady=(0, 6))

        tk.Checkbutton(
            row2,
            text="自动识别弹窗",
            variable=self.auto_watch_var,
            fg=ACCENT_GREEN,
            bg=BG_CARD,
            selectcolor=BG_DARK,
            activebackground=BG_CARD,
            activeforeground=ACCENT_GREEN,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left", padx=(0, 10))

        tk.Checkbutton(
            row2,
            text="选完自动收起",
            variable=self.auto_collapse_var,
            fg=FG_TEXT,
            bg=BG_CARD,
            selectcolor=BG_DARK,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left")

        row3 = tk.Frame(controls, bg=BG_CARD)
        row3.pack(fill="x")

        tk.Button(
            row3,
            text="手动截屏",
            command=self._on_capture_click,
            bg="#2563EB",
            fg="white",
            relief="flat",
            padx=9,
            pady=4,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            row3,
            text="导入截图",
            command=self._on_open_image_click,
            bg="#334155",
            fg="white",
            relief="flat",
            padx=9,
            pady=4,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            row3,
            text="模拟自动弹窗",
            command=self._on_simulate_auto_popup,
            bg="#059669",
            fg="white",
            relief="flat",
            padx=9,
            pady=4,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            row3,
            text="对局基准",
            command=self._open_benchmark_dialog,
            bg="#7C3AED",
            fg="white",
            relief="flat",
            padx=9,
            pady=4,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left")

        self.cards_frame = tk.Frame(self.body, bg=BG_DARK, padx=10)
        self.cards_frame.pack(fill="both", expand=True)
        self._render_empty_cards()

        self.hero_frame = tk.Frame(self.body, bg=BG_CARD, padx=12, pady=10)
        self.hero_frame.pack(fill="x", padx=10, pady=(6, 4))

        hero_top = tk.Frame(self.hero_frame, bg=BG_CARD)
        hero_top.pack(fill="x")
        self.hero_title_label = tk.Label(
            hero_top,
            text="",
            fg=ACCENT_GOLD,
            bg=BG_CARD,
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self.hero_title_label.pack(side="left")

        tk.Button(
            hero_top,
            text="英雄百科 ↗",
            command=lambda: self.current_hero_url and webbrowser.open(self.current_hero_url),
            bg="#1E293B",
            fg="#38BDF8",
            relief="flat",
            padx=6,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="right")

        self.hero_label = tk.Label(
            self.hero_frame,
            text="",
            fg=FG_TEXT,
            bg=BG_CARD,
            justify="left",
            anchor="w",
            font=("Microsoft YaHei UI", 9),
        )
        self.hero_label.pack(fill="x", pady=(4, 0))

        tk.Label(
            self.body,
            textvariable=self.status_var,
            fg=FG_MUTED,
            bg=BG_DARK,
            anchor="w",
            padx=12,
            pady=6,
            font=("Microsoft YaHei UI", 8),
        ).pack(fill="x", side="bottom")

    def _start_drag(self, event: tk.Event) -> None:
        self.drag_offset = (event.x, event.y)

    def _on_drag(self, event: tk.Event) -> None:
        x = self.root.winfo_x() + event.x - self.drag_offset[0]
        y = self.root.winfo_y() + event.y - self.drag_offset[1]
        self.root.geometry(f"+{x}+{y}")

    def _on_close(self) -> None:
        self.stop_event.set()
        self.root.destroy()

    def _toggle_mini_mode(self) -> None:
        self._set_mini_mode(not self.is_mini)

    def _set_mini_mode(self, mini: bool) -> None:
        self.is_mini = mini
        x = self.root.winfo_x()
        y = self.root.winfo_y()
        if mini:
            self.body.pack_forget()
            self.toggle_btn.config(text="展开")
            self.title_label.config(text=f"● HEXBOX · {self.hero_var.get()}")
            self.root.geometry(f"250x36+{x}+{y}")
        else:
            self.body.pack(fill="both", expand=True)
            self.toggle_btn.config(text="收起")
            self.title_label.config(text="● HEXBOX · 自动识别")
            self.root.geometry(f"580x690+{x}+{y}")
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)

    def _render_empty_cards(self) -> None:
        for widget in self.cards_frame.winfo_children():
            widget.destroy()
        tk.Label(
            self.cards_frame,
            text="自动监听已就绪：\n• 游戏中自动读取英雄、阶段与敌方阵容偏向\n• 检测到海克斯三选一界面时自动弹窗推荐\n• 支持点击【对局基准】对比全服伤害/承伤/治疗分位",
            fg=FG_MUTED,
            bg=BG_DARK,
            pady=32,
            justify="left",
            font=("Microsoft YaHei UI", 9),
        ).pack(fill="both", expand=True)

    def _refresh_hero_guide(self) -> None:
        guide = get_hero_guide(self.dataset, self.hero_var.get().strip())
        self.current_hero_url = guide.insight_url
        wr = f"{guide.win_rate * 100:.2f}%" if guide.win_rate is not None else "-"
        pr = f"{guide.pick_rate * 100:.2f}%" if guide.pick_rate is not None else "-"
        starter = " + ".join(guide.starter_items) if guide.starter_items else "-"
        core = " → ".join(guide.core_items) if guide.core_items else "-"
        self.hero_title_label.config(text=f"{guide.hero_name}   胜率 {wr}   选取 {pr}")
        self.hero_label.config(
            text=(
                f"出门装：{starter}\n"
                f"核心公式装：{core}\n"
                f"加点推荐：主副 {guide.skill_order}    序列：{guide.skill_seq}"
            )
        )

    def _get_engine(self) -> AugmentOcrEngine:
        if self.ocr_engine is None:
            self.ocr_engine = AugmentOcrEngine(self.dataset)
        return self.ocr_engine

    def _start_auto_watcher(self) -> None:
        def loop() -> None:
            while not self.stop_event.is_set():
                time.sleep(1.0)
                if self.stop_event.is_set():
                    break
                state = fetch_live_game_state()
                if state.in_game and state.champion_name:
                    inferred_stage = infer_stage_from_level(state.level)
                    inferred_comp = classify_enemy_comp(self.dataset, state.enemy_champions)
                    self.root.after(
                        0,
                        lambda c=state.champion_name, s=inferred_stage, cp=inferred_comp: self._sync_live_hero(c, s, cp),
                    )

                if not self.auto_watch_var.get() or self.busy:
                    continue
                try:
                    img = capture_fullscreen()
                    engine = self._get_engine()
                    matched, boxes = engine.recognize_image(img, min_confidence=65.0, title_crop_only=True)
                    if len(matched) >= 2:
                        self.miss_streak = 0
                        sig = tuple(m["augment_name"] for m in matched)
                        if sig != self.last_signature or self.is_mini:
                            self.last_signature = sig
                            recs = score_augments(
                                self.dataset,
                                matched,
                                stage=int(self.stage_var.get()),
                                hero_name=self.hero_var.get().strip(),
                                enemy_comp=self.comp_var.get(),
                            )
                            source = boxes[0].source if boxes else "grid"
                            self.root.after(0, lambda r=recs, src=source: self._trigger_auto_popup(r, src))
                    else:
                        if self.last_signature is not None:
                            self.miss_streak += 1
                            if self.auto_collapse_var.get() and not self.is_mini and self.miss_streak >= 3:
                                self.last_signature = None
                                self.root.after(0, lambda: self._set_mini_mode(True))
                except Exception:
                    pass

        threading.Thread(target=loop, daemon=True).start()

    def _sync_live_hero(self, champion_name: str, stage: int, enemy_comp: str) -> None:
        if champion_name in self.dataset.champions and self.hero_var.get() != champion_name:
            self.hero_var.set(champion_name)
            self._refresh_hero_guide()
        if int(self.stage_var.get()) != stage:
            self.stage_var.set(stage)
        if self.comp_var.get() != enemy_comp:
            self.comp_var.set(enemy_comp)

    def _trigger_auto_popup(self, recs: list[AugmentRecommendation], source: str) -> None:
        if self.is_mini:
            self._set_mini_mode(False)
        self._render_recommendations(recs, source, auto_triggered=True)

    def _run_pipeline_async(self, image_loader, label: str, auto_popup: bool = False) -> None:
        if self.busy:
            return
        self.busy = True
        self.status_var.set(f"正在{label}...")

        def worker() -> None:
            try:
                img = image_loader()
                engine = self._get_engine()
                matched, boxes = engine.recognize_image(img)
                recs = score_augments(
                    self.dataset,
                    matched,
                    stage=int(self.stage_var.get()),
                    hero_name=self.hero_var.get().strip(),
                    enemy_comp=self.comp_var.get(),
                )
                source = boxes[0].source if boxes else "grid"
                self.root.after(0, lambda: self._on_manual_done(recs, source, auto_popup))
            except Exception as exc:
                self.root.after(0, lambda: self._on_pipeline_error(str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _on_manual_done(self, recs: list[AugmentRecommendation], source: str, auto_popup: bool) -> None:
        self.busy = False
        if auto_popup and self.is_mini:
            self._set_mini_mode(False)
        self._render_recommendations(recs, source, auto_triggered=auto_popup)

    def _render_recommendations(self, recs: list[AugmentRecommendation], source: str, auto_triggered: bool) -> None:
        for widget in self.cards_frame.winfo_children():
            widget.destroy()

        if not recs:
            tk.Label(
                self.cards_frame,
                text="未识别到已知海克斯强化文字，请确认画面中有三选一卡片。",
                fg="#FCA5A5",
                bg=BG_DARK,
                pady=30,
                font=("Microsoft YaHei UI", 10),
            ).pack(fill="both", expand=True)
            self.status_var.set("识别完成：未匹配到海克斯卡片")
            return

        for rec in recs:
            card_bg = BG_BEST if rec.is_best else BG_CARD
            border_color = ACCENT_GREEN if rec.is_best else "#334155"
            box = tk.Frame(self.cards_frame, bg=card_bg, highlightbackground=border_color, highlightthickness=2, padx=12, pady=9)
            box.pack(fill="x", pady=4)

            top = tk.Frame(box, bg=card_bg)
            top.pack(fill="x")
            badge = "★ 推荐首选  " if rec.is_best else f"候选 #{rec.slot_index + 1}  "
            tk.Label(
                top,
                text=f"{badge}{rec.augment_name}",
                fg=ACCENT_GOLD if rec.is_best else FG_TEXT,
                bg=card_bg,
                font=("Microsoft YaHei UI", 11, "bold"),
            ).pack(side="left")

            if rec.insight_url:
                tk.Button(
                    top,
                    text="百科 ↗",
                    command=lambda u=rec.insight_url: webbrowser.open(u),
                    bg=card_bg,
                    fg="#38BDF8",
                    relief="flat",
                    padx=4,
                    font=("Microsoft YaHei UI", 8),
                ).pack(side="right", padx=(6, 0))

            tk.Label(
                top,
                text=f"综合分 {rec.score:.1f}",
                fg=ACCENT_GREEN if rec.is_best else FG_TEXT,
                bg=card_bg,
                font=("Microsoft YaHei UI", 10, "bold"),
            ).pack(side="right")

            shift_str = f"{rec.stage_shift * 100.0:+.2f}%"
            matchup_str = f"{rec.matchup_delta * 100.0:+.2f}%"
            comp_label = COMP_LABELS.get(rec.enemy_comp, rec.enemy_comp)
            detail = (
                f"稀有度：{rec.rarity}   梯度：T{rec.tier}   "
                f"S{self.stage_var.get()}偏移：{shift_str}   "
                f"{comp_label}：{matchup_str}   "
                f"OCR：{rec.match_confidence:.0f}%"
            )
            tk.Label(
                box,
                text=detail,
                fg=FG_MUTED,
                bg=card_bg,
                anchor="w",
                font=("Microsoft YaHei UI", 8),
            ).pack(fill="x", pady=(4, 0))

        mode_tag = "自动弹窗推荐" if auto_triggered else "手动识别"
        self.status_var.set(f"{mode_tag}完成（定位: {source}），匹配 {len(recs)} 张卡片")

    def _open_benchmark_dialog(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("赛后/对局表现基准对比")
        win.geometry("360x260")
        win.configure(bg=BG_DARK)
        win.attributes("-topmost", True)

        hero = self.hero_var.get().strip()
        tk.Label(win, text=f"{hero} · 每分钟数据全服分位评估", fg=ACCENT_GOLD, bg=BG_DARK, font=("Microsoft YaHei UI", 10, "bold")).pack(pady=10)

        form = tk.Frame(win, bg=BG_CARD, padx=14, pady=10)
        form.pack(fill="x", padx=12)

        fields = [
            ("对局时长(分钟):", "18"),
            ("总造成伤害:", "42000"),
            ("总承受伤害:", "25000"),
            ("总治疗量:", "4500"),
        ]
        entries: list[tk.Entry] = []
        for idx, (lbl, default_val) in enumerate(fields):
            tk.Label(form, text=lbl, fg=FG_TEXT, bg=BG_CARD, font=("Microsoft YaHei UI", 9)).grid(row=idx, column=0, sticky="w", pady=3)
            e = tk.Entry(form, width=16)
            e.insert(0, default_val)
            e.grid(row=idx, column=1, padx=(8, 0), pady=3)
            entries.append(e)

        res_label = tk.Label(win, text="", fg=ACCENT_GREEN, bg=BG_DARK, justify="left", font=("Microsoft YaHei UI", 9))
        res_label.pack(pady=8)

        def calc() -> None:
            try:
                mins, dmg, taken, heal = (float(e.get()) for e in entries)
                ev = evaluate_postgame_benchmark(self.dataset, hero, mins, dmg, taken, heal)
                if not ev:
                    res_label.config(text="未找到该英雄的基准数据或时长无效", fg="#FCA5A5")
                    return
                res_label.config(
                    text=(
                        f"样本数: {ev.games:,}\n"
                        f"分均输出: {ev.dmg_per_min:.0f} (超越 {ev.dmg_percentile}% 玩家)\n"
                        f"分均承伤: {ev.taken_per_min:.0f} (超越 {ev.taken_percentile}% 玩家)\n"
                        f"分均治疗: {ev.heal_per_min:.0f} (超越 {ev.heal_percentile}% 玩家)"
                    ),
                    fg=ACCENT_GREEN,
                )
            except Exception:
                res_label.config(text="请输入有效数字", fg="#FCA5A5")

        tk.Button(win, text="计算全服分位", command=calc, bg="#7C3AED", fg="white", relief="flat", padx=12, pady=4).pack()
        calc()

    def _on_pipeline_error(self, message: str) -> None:
        self.busy = False
        self.status_var.set(f"识别出错: {message}")

    def _on_capture_click(self) -> None:
        self._run_pipeline_async(capture_fullscreen, "截取当前屏幕", auto_popup=False)

    def _on_open_image_click(self) -> None:
        path = filedialog.askopenfilename(
            title="选择游戏截图",
            filetypes=[("Image Files", "*.png;*.jpg;*.jpeg;*.bmp")],
        )
        if not path:
            return
        self._run_pipeline_async(lambda: Image.open(path).convert("RGB"), f"读取 {Path(path).name}", auto_popup=False)

    def _on_simulate_auto_popup(self) -> None:
        mock_path = Path(__file__).resolve().parent / "test_cards.png"
        create_mock_screenshot(mock_path)
        self._set_mini_mode(True)
        self.root.after(
            700,
            lambda: self._run_pipeline_async(
                lambda: Image.open(mock_path).convert("RGB"),
                "模拟自动识别并弹窗",
                auto_popup=True,
            ),
        )


def main() -> None:
    root = tk.Tk()
    HexDemoApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
