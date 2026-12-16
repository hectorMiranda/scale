"""KeyboardMe -- type a block of text into whatever window you click into.

Built as an embeddable panel (a ttk.Frame) so it lives as a tab inside the one
Minux PowerToys window.

Flow:
  1. Paste or type the text, pick a speed (WPM, a preset, or a total duration).
  2. Hit *Type*. A big countdown shows on screen -- the window stays put (your
     target is usually on another monitor), so during the countdown you click
     into the target window to give it keyboard focus.
  3. When the countdown ends, the text is typed into whatever window has focus,
     at a human cadence, never faster than a person could.

Panic stop: press Esc, click *Stop*, or (on by default) just move the mouse --
typing halts the moment the pointer moves from where it was when typing began.
*Resume* then continues from the exact character where it stopped.
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Optional

try:
    import tkinter as tk
    from tkinter import ttk, messagebox, colorchooser
except Exception:  # pragma: no cover - headless
    tk = None  # type: ignore

from ..typing_engine import (
    TypingProfile, build_plan, prepend_backspace, resume_point, run_plan, source_progress,
)
from ..platform_input import IS_WINDOWS, make_default_sink, mouse_moved, get_cursor_pos
from ..widgets import LineNumberedText, IconButton, RibbonGroup, RIBBON_BG

# (icon, label, wpm) -- the speed presets, each with its own critter/speed icon.
PRESETS = [
    ("turtle", "Slow & careful", 35),
    ("walk", "Natural", 70),
    ("rabbit", "Fast", 110),
    ("bolt", "Human max", 160),
]
MAX_HUMAN_WPM = 160

# Background tints for marking text that has already been typed. All light, so
# the dark editor text stays readable on top of them.
TYPED_COLORS = [
    ("Green", "#c8f1d4"),
    ("Blue", "#cfe0ff"),
    ("Yellow", "#fff1a6"),
    ("Orange", "#ffdcb5"),
    ("Purple", "#e4d7ff"),
    ("Pink", "#ffd3e4"),
    ("Gray", "#e0e0e0"),
]
DEFAULT_TYPED_COLOR = TYPED_COLORS[0][1]


if tk is not None:
    _Base = ttk.Frame
else:  # pragma: no cover
    _Base = object


class KeyboardMePanel(_Base):
    def __init__(self, master) -> None:
        super().__init__(master, padding=12)
        self._abort = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._events: "queue.Queue[tuple]" = queue.Queue()
        self._flashing = False
        self._flash_on = False
        self._zoom_host = None       # set by the launcher (set_zoom_host)
        self._percent_fn = None
        self.typed_color = DEFAULT_TYPED_COLOR   # "" = don't mark typed text
        self._src_map = [0]          # printable keystrokes -> source chars typed
        self._marked = 0             # source chars already tagged this run
        self._active_plan = None     # plan of the current/last run
        self._run_total = 0          # chars in the whole run, across resumes
        self._resume = None          # {"stray", "total"} once a run was cut short
        self._build_ui()
        self.winfo_toplevel().bind("<Escape>", lambda _e: self._stop())
        self.after(60, self._pump)

    # ----- UI -------------------------------------------------------------- #
    def _sep(self, parent) -> None:
        ttk.Separator(parent, orient="vertical").pack(side="left", fill="y", padx=4, pady=3)

    def _build_ui(self) -> None:
        # Shared state variables (names kept so settings/behaviour are unchanged).
        self.mode = tk.StringVar(value="wpm")
        self.duration_min = tk.DoubleVar(value=60.0)
        self.countdown = tk.IntVar(value=5)
        self.add_typos = tk.BooleanVar(value=False)
        self.stop_on_move = tk.BooleanVar(value=True)
        self._icon_buttons = []     # for relayout on text-size change
        self._ribbon_groups = []    # for caption show/hide when space is tight
        self._fine_visible = True
        self._compact_level = 0
        self._reflowing = False
        self._reflow_after = None

        # ---- Office-style ribbon ------------------------------------------ #
        ribbon = tk.Frame(self, background=RIBBON_BG, bd=1, relief="solid",
                          highlightthickness=0)
        ribbon.configure(relief="flat")
        ribbon.pack(fill="x", pady=(0, 6))
        self._ribbon = ribbon

        # Clipboard group.
        g = self._grp(ribbon, "Clipboard")
        g.pack(side="left", fill="y", padx=(2, 0), pady=1)
        self._ib(g.body, "reset", "Reset", self._reset_text).pack(side="left")
        self._ib(g.body, "paste", "Clear & paste", self._clear_and_paste).pack(side="left")
        self._sep(ribbon)

        # Speed group.
        g = self._grp(ribbon, "Speed")
        g.pack(side="left", fill="y", pady=1)
        self._mode_btns = {
            "wpm": self._ib(g.body, "gauge", "By speed", lambda: self._set_mode("wpm")),
            "duration": self._ib(g.body, "clock", "By time", lambda: self._set_mode("duration")),
        }
        self._mode_btns["wpm"].pack(side="left")
        self._mode_btns["duration"].pack(side="left")
        self._preset_btns = {}
        for icon, label, val in PRESETS:
            b = self._ib(g.body, icon, label, lambda v=val: self._apply_preset(v))
            b.pack(side="left")
            self._preset_btns[val] = b
        # Fine speed + duration controls, stacked under the preset row.
        fine = tk.Frame(g.body, background=RIBBON_BG)
        fine.pack(side="left", padx=(6, 2))
        self._fine = fine
        self.wpm_scale = ttk.Scale(fine, from_=15, to=MAX_HUMAN_WPM, length=120,
                                   orient="horizontal")
        self.wpm_scale.set(70)
        # Wire the callback only after the initial value is set, so it doesn't
        # fire before the rest of the ribbon exists.
        self.wpm_scale.configure(command=lambda _v: self._on_wpm_change())
        self.wpm_scale.grid(row=0, column=0, sticky="w")
        self.wpm_label = ttk.Label(fine, text="70 WPM", background=RIBBON_BG,
                                   width=8, foreground="#444b53")
        self.wpm_label.grid(row=0, column=1, sticky="w", padx=(6, 0))
        dline = tk.Frame(fine, background=RIBBON_BG)
        dline.grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        tk.Label(dline, text="minutes:", background=RIBBON_BG,
                 foreground="#8a8a8a").pack(side="left")
        ttk.Spinbox(dline, from_=0.1, to=600, increment=1, width=7,
                    textvariable=self.duration_min,
                    command=self._refresh_estimate).pack(side="left", padx=(4, 0))
        self._sep(ribbon)

        # Options group.
        g = self._grp(ribbon, "Options")
        g.pack(side="left", fill="y", pady=1)
        cd = tk.Frame(g.body, background=RIBBON_BG)
        cd.pack(side="left", padx=(4, 2))
        tk.Label(cd, text="Countdown", background=RIBBON_BG,
                 foreground="#8a8a8a").pack(side="top")
        cdrow = tk.Frame(cd, background=RIBBON_BG)
        cdrow.pack(side="top")
        ttk.Spinbox(cdrow, from_=0, to=60, width=4, textvariable=self.countdown,
                    command=self._refresh_estimate).pack(side="left")
        tk.Label(cdrow, text="s", background=RIBBON_BG,
                 foreground="#8a8a8a").pack(side="left", padx=(2, 0))
        self._typo_btn = self._ib(g.body, "pencil", "Typos", self._toggle_typos)
        self._typo_btn.pack(side="left")
        self._move_btn = self._ib(g.body, "mouse", "Stop on move", self._toggle_move)
        self._move_btn.pack(side="left")
        self._sep(ribbon)

        # Run group.
        g = self._grp(ribbon, "Run")
        g.pack(side="left", fill="y", pady=1)
        self.type_btn = self._ib(g.body, "play", "Type", self._start, accent="#1a8a4a")
        self.type_btn.pack(side="left")
        self.type_sel_btn = self._ib(g.body, "playsel", "Type selection",
                                     self._start_selection, accent="#1a8a4a")
        self.type_sel_btn.pack(side="left")
        self.resume_btn = self._ib(g.body, "resume", "Resume", self._start_resume,
                                   accent="#1a8a4a")
        self.resume_btn.pack(side="left")
        self.resume_btn.set_enabled(False)
        self.stop_btn = self._ib(g.body, "stop", "Stop", self._stop, accent="#c0392b")
        self.stop_btn.pack(side="left")
        self.stop_btn.set_enabled(False)
        self._sep(ribbon)

        # Marking group: what has been typed gets a coloured background.
        g = self._grp(ribbon, "Marking")
        g.pack(side="left", fill="y", pady=1)
        self._color_btn = self._ib(g.body, "highlight", "Mark color", self._color_menu,
                                  accent=DEFAULT_TYPED_COLOR)
        self._color_btn.pack(side="left")
        self._ib(g.body, "eraser", "Clear marks", self._clear_marks).pack(side="left")

        # Text-size group, pinned to the right end of the ribbon (replaces the
        # old separate header row). Drives the app-wide zoom via the launcher.
        tg = self._grp(ribbon, "Text size")
        tg.pack(side="right", fill="y", padx=(0, 2), pady=1)
        self._ib(tg.body, "zoomout", "Smaller", lambda: self._do_zoom(-0.1)).pack(side="left")
        self._zoom_lbl = tk.Label(tg.body, text="100%", width=5, background=RIBBON_BG,
                                  foreground="#444b53")
        self._zoom_lbl.pack(side="left")
        self._ib(tg.body, "zoomin", "Larger", lambda: self._do_zoom(+0.1)).pack(side="left")
        ttk.Separator(ribbon, orient="vertical").pack(side="right", fill="y", padx=4, pady=3)

        # Status / typing alert, living in the toolbar (flashes during countdown).
        alert = tk.Frame(ribbon, background=RIBBON_BG)
        alert.pack(side="right", fill="both", expand=True, padx=(6, 2), pady=3)
        self._alert = alert
        self.banner_wrap = tk.Frame(alert, highlightthickness=0, background=RIBBON_BG)
        self.banner_wrap.pack(fill="both", expand=True)
        self.banner = tk.Label(self.banner_wrap, text="", font="MinuxTitle",
                               fg="#064e3b", background=RIBBON_BG)
        self.banner.pack(fill="both", expand=True)

        # ---- Editor ------------------------------------------------------- #
        self.editor = LineNumberedText(self, on_change=self._refresh_estimate,
                                       on_caret=self._on_caret, height=8)
        self.editor.pack(fill="both", expand=True, pady=(0, 2))
        self.text = self.editor.text  # existing code types/reads through self.text
        self.text.focus_set()
        # Selection changes update the estimate and the Type-selection button.
        self.text.bind("<<Selection>>", lambda _e: self._refresh_estimate(), add="+")
        # Text that has been typed out is tagged "typed" (selection stays on top).
        self.text.tag_configure("typed", background=self.typed_color)
        self.text.tag_raise("sel")

        # Editor status strip: Ln/Col on the left, live typing estimate on the right.
        estrip = ttk.Frame(self)
        estrip.pack(fill="x", pady=(0, 4))
        self.caret_lbl = ttk.Label(estrip, text="Ln 1, Col 1", foreground="#888")
        self.caret_lbl.pack(side="left")
        self.estimate_lbl = ttk.Label(estrip, text="", foreground="#0a6", anchor="e")
        self.estimate_lbl.pack(side="right")

        # ---- Bottom status bar (progress + messages) ---------------------- #
        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.pack(fill="x", pady=(2, 1))
        self.status = ttk.Label(self, text=self._platform_hint(), foreground="#666")
        self.status.pack(anchor="w")

        self._sync_mode()
        self._refresh_estimate()

        # Make the ribbon responsive: when it can't fit, shed labels/captions.
        ribbon.bind("<Configure>", lambda _e: self._schedule_reflow())
        self.after(120, self._reflow)

    # ----- responsive ribbon ----------------------------------------------- #
    _MAX_LEVEL = 3   # 0 full | 1 icon-only | 2 +no captions | 3 +no fine slider

    def _schedule_reflow(self) -> None:
        if self._reflowing:
            return
        if self._reflow_after is not None:
            try:
                self.after_cancel(self._reflow_after)
            except Exception:
                pass
        self._reflow_after = self.after(60, self._reflow)

    def _reflow(self) -> None:
        self._reflow_after = None
        if not hasattr(self, "_ribbon"):
            return
        avail = self._ribbon.winfo_width()
        if avail <= 1:
            return
        self._reflowing = True
        try:
            chosen = self._MAX_LEVEL
            for level in range(0, self._MAX_LEVEL + 1):
                self._apply_level(level)
                self._ribbon.update_idletasks()
                if self._ribbon_need() <= avail:
                    chosen = level
                    break
            self._compact_level = chosen
        finally:
            self._reflowing = False

    def _ribbon_need(self) -> int:
        need = 0
        for child in self._ribbon.winfo_children():
            if child is self._alert:
                need += 36          # the alert cell can shrink; reserve a little
            else:
                need += child.winfo_reqwidth()
        return need + 8

    def _apply_level(self, level: int) -> None:
        compact = level >= 1
        for b in self._icon_buttons:
            b.set_compact(compact)
        show_caption = level < 2
        for g in self._ribbon_groups:
            g.set_caption_visible(show_caption)
        want_fine = level < 3
        if want_fine != self._fine_visible:
            self._fine_visible = want_fine
            if want_fine:
                self._fine.pack(side="left", padx=(6, 2))
            else:
                self._fine.pack_forget()

    def _ib(self, parent, icon, text, command, accent=None):
        b = IconButton(parent, icon, text=text, command=command, accent=accent)
        self._icon_buttons.append(b)
        return b

    def _grp(self, parent, title):
        g = RibbonGroup(parent, title)
        self._ribbon_groups.append(g)
        return g

    def _platform_hint(self) -> str:
        return ("Ready." if IS_WINDOWS else
                "Simulation mode (not on Windows): keystrokes are logged, not sent.")

    # ----- behaviour ------------------------------------------------------- #
    def _set_wpm(self, wpm) -> None:
        # A disabled ttk.Scale ignores .set(), so always enable before setting;
        # _sync_mode() restores the correct enabled/disabled state afterwards.
        self.wpm_scale.configure(state="normal")
        self.wpm_scale.set(float(wpm))

    def _apply_preset(self, wpm: int) -> None:
        self.mode.set("wpm")
        self._set_wpm(wpm)
        self._sync_mode()

    def _set_mode(self, mode: str) -> None:
        self.mode.set(mode)
        self._sync_mode()

    def _on_wpm_change(self) -> None:
        self._refresh_estimate()
        self._update_toggles()

    def _toggle_typos(self) -> None:
        self.add_typos.set(not self.add_typos.get())
        self._update_toggles()
        self._refresh_estimate()

    def _toggle_move(self) -> None:
        self.stop_on_move.set(not self.stop_on_move.get())
        self._update_toggles()

    def _update_toggles(self) -> None:
        """Reflect the current state in the ribbon's toggle buttons."""
        if not hasattr(self, "_move_btn"):   # still being built
            return
        is_wpm = self.mode.get() == "wpm"
        self._mode_btns["wpm"].set_active(is_wpm)
        self._mode_btns["duration"].set_active(not is_wpm)
        cur = self._current_wpm()
        for val, b in self._preset_btns.items():
            b.set_active(is_wpm and cur == val)
        self._typo_btn.set_active(self.add_typos.get())
        self._move_btn.set_active(self.stop_on_move.get())

    def _sync_mode(self) -> None:
        self.wpm_scale.configure(state="normal" if self.mode.get() == "wpm" else "disabled")
        self._update_toggles()
        self._refresh_estimate()

    def _current_wpm(self) -> int:
        return max(15, min(MAX_HUMAN_WPM, int(round(float(self.wpm_scale.get())))))

    def _profile(self) -> TypingProfile:
        return TypingProfile(wpm=self._current_wpm(), max_human_wpm=MAX_HUMAN_WPM,
                             typo_chance=0.03 if self.add_typos.get() else 0.0)

    def _get_text(self) -> str:
        return self.text.get("1.0", "end-1c")

    def _get_selected_text(self) -> str:
        """The highlighted text in the editor, or "" when nothing is selected."""
        try:
            if self.text.tag_ranges("sel"):
                return self.text.get("sel.first", "sel.last")
        except tk.TclError:
            pass
        return ""

    def _set_text(self, value: str) -> None:
        self._resume = None          # new content: the old stop point is meaningless
        self.text.delete("1.0", "end")
        if value:
            self.text.insert("1.0", value)
        self.text.focus_set()
        self.editor.refresh()        # programmatic change: redraw gutter/caret
        self._refresh_estimate()

    def _reset_text(self) -> None:
        self._set_text("")

    def _clear_and_paste(self) -> None:
        try:
            clip = self.clipboard_get()
        except Exception:
            clip = ""          # empty or non-text clipboard
        self._set_text(clip)

    def _plan(self, text: Optional[str] = None):
        prof = self._profile()
        text = self._get_text() if text is None else text
        if self.mode.get() == "duration":
            return build_plan(text, prof,
                              target_seconds=max(self.duration_min.get(), 0.1) * 60.0, seed=1)
        return build_plan(text, prof, seed=1)

    def _on_caret(self, line: int, col: int) -> None:
        if hasattr(self, "caret_lbl"):
            self.caret_lbl.configure(text=f"Ln {line}, Col {col}")

    def on_font_scaled(self) -> None:
        """Called by the launcher after the app text size changes."""
        self.after_idle(self.editor.refresh)
        for b in self._icon_buttons:
            try:
                b.relayout()
            except Exception:
                pass
        self._update_zoom_label()

    # ----- text-size (zoom) wiring ----------------------------------------- #
    def set_zoom_host(self, zoom_fn, percent_fn) -> None:
        """The launcher wires the app-wide zoom into this panel's ribbon."""
        self._zoom_host = zoom_fn
        self._percent_fn = percent_fn
        self._update_zoom_label()

    def _do_zoom(self, delta: float) -> None:
        if self._zoom_host:
            self._zoom_host(delta)

    def _update_zoom_label(self) -> None:
        if self._percent_fn and hasattr(self, "_zoom_lbl"):
            try:
                self._zoom_lbl.configure(text=f"{self._percent_fn()}%")
            except Exception:
                pass

    def _refresh_estimate(self) -> None:
        if not hasattr(self, "wpm_label"):
            return
        self.wpm_label.configure(text=f"{self._current_wpm()} WPM")
        sel = self._get_selected_text()
        running = bool(self._worker and self._worker.is_alive())
        if hasattr(self, "type_sel_btn"):
            self.type_sel_btn.set_enabled(bool(sel) and not running)
            self.resume_btn.set_enabled(bool(self._resume_text()) and not running)
        text = sel or self._get_text()
        n = len(text)
        if not n:
            self.estimate_lbl.configure(text="")
            return
        plan = self._plan(text)
        what = "selection: " if sel else ""
        self.estimate_lbl.configure(
            text=f"{what}≈ {_fmt_duration(plan.total_seconds)} to type  ·  "
                 f"{n} chars  ·  peak {plan.peak_wpm():.0f} WPM (cap {MAX_HUMAN_WPM})")

    # ----- settings persistence ------------------------------------------- #
    def get_settings(self) -> dict:
        return {
            "mode": self.mode.get(),
            "wpm": self._current_wpm(),
            "duration_min": float(self.duration_min.get()),
            "countdown": int(self.countdown.get()),
            "add_typos": bool(self.add_typos.get()),
            "stop_on_move": bool(self.stop_on_move.get()),
            "typed_color": self.typed_color,
        }

    def apply_settings(self, d: dict) -> None:
        if not isinstance(d, dict):
            return
        try:
            if "mode" in d:
                self.mode.set(d["mode"])
            if "wpm" in d:
                self._set_wpm(d["wpm"])
            if "duration_min" in d:
                self.duration_min.set(float(d["duration_min"]))
            if "countdown" in d:
                self.countdown.set(int(d["countdown"]))
            if "add_typos" in d:
                self.add_typos.set(bool(d["add_typos"]))
            if "stop_on_move" in d:
                self.stop_on_move.set(bool(d["stop_on_move"]))
            if isinstance(d.get("typed_color"), str):
                self._set_typed_color(d["typed_color"])
        except Exception:
            pass
        self._sync_mode()
        self._refresh_estimate()

    # ----- marking typed text --------------------------------------------- #
    def _mark_typed(self, printable_done: int) -> None:
        """Colour the source text typed so far in this run."""
        if not self.typed_color:
            return
        m = self._src_map
        src = m[min(max(printable_done, 0), len(m) - 1)]
        if src <= self._marked:
            return
        try:
            self.text.tag_add("typed", f"km_start + {self._marked} chars",
                              f"km_start + {src} chars")
            self.text.see(f"km_start + {src} chars")
        except tk.TclError:
            return
        self._marked = src

    def _clear_marks(self) -> None:
        self.text.tag_remove("typed", "1.0", "end")

    def _set_typed_color(self, color: str) -> None:
        self.typed_color = color or ""
        if color:
            self.text.tag_configure("typed", background=color)
            self._color_btn.set_accent(color)
        else:
            self.text.tag_remove("typed", "1.0", "end")
            self._color_btn.set_accent(None)

    def _color_menu(self) -> None:
        menu = tk.Menu(self, tearoff=0)
        choice = tk.StringVar(value=self.typed_color)
        menu._choice = choice   # keep the var alive while the menu is up
        for name, hexv in TYPED_COLORS:
            menu.add_radiobutton(label=name, variable=choice, value=hexv,
                                 background=hexv, activebackground=hexv,
                                 command=lambda v=hexv: self._set_typed_color(v))
        menu.add_command(label="Custom color...", command=self._pick_custom_color)
        menu.add_separator()
        menu.add_radiobutton(label="Don't mark typed text", variable=choice, value="",
                             command=lambda: self._set_typed_color(""))
        b = self._color_btn
        try:
            menu.tk_popup(b.winfo_rootx(), b.winfo_rooty() + b.winfo_height())
        finally:
            menu.grab_release()

    def _pick_custom_color(self) -> None:
        _rgb, hexv = colorchooser.askcolor(color=self.typed_color or DEFAULT_TYPED_COLOR,
                                           title="Colour for typed text", parent=self)
        if hexv:
            self._set_typed_color(hexv)

    # ----- run / stop ------------------------------------------------------ #
    def _start(self) -> None:
        if not self._get_text():
            messagebox.showinfo("KeyboardMe", "Type or paste some text first.")
            return
        self._begin(self._get_text(), "1.0")

    def _start_selection(self) -> None:
        """Type only the highlighted part of the editor."""
        sel = self._get_selected_text()
        if not sel:
            messagebox.showinfo("KeyboardMe", "Select some text in the editor first.")
            return
        self._begin(sel, self.text.index("sel.first"), selection=True)

    def _resume_text(self) -> str:
        """What is left to type after an interrupted run, or ""."""
        if not self._resume:
            return ""
        return self.text.get("km_resume", "km_resume_end")

    def _start_resume(self) -> None:
        """Continue an interrupted run from where it stopped."""
        text = self._resume_text()
        if text:
            self._begin(text, self.text.index("km_resume"), resume=self._resume)

    def _save_resume_point(self, strokes_sent: int) -> None:
        """Remember where the run that just stopped got to.

        Kept as Tk marks so the point follows the text if it is edited before
        resuming. If nothing was sent (cancelled in the countdown) any earlier
        stop point is left alone.
        """
        if not strokes_sent:
            return
        if strokes_sent >= len(self._active_plan.strokes):
            self._resume = None
            return
        src, stray = resume_point(self._active_plan, strokes_sent)
        self._set_mark("km_resume", f"km_start + {src} chars", "left")
        self._set_mark("km_resume_end", "km_end", self.text.mark_gravity("km_end"))
        self._resume = {"stray": stray, "total": self._run_total}

    def _set_mark(self, name: str, index: str, gravity: str) -> None:
        self.text.mark_set(name, index)
        self.text.mark_gravity(name, gravity)

    def _begin(self, text: str, start_index: str = "1.0", selection: bool = False,
               resume: Optional[dict] = None) -> None:
        if self._worker and self._worker.is_alive():
            return
        prof = self._profile()
        total = max(resume["total"], len(text)) if resume else len(text)
        if self.mode.get() == "duration":
            # The duration covers the whole text; a resumed run gets its share.
            seconds = max(self.duration_min.get(), 0.1) * 60.0 * len(text) / total
            plan = build_plan(text, prof, target_seconds=seconds)
        else:
            plan = build_plan(text, prof)
        if resume and resume["stray"]:
            prepend_backspace(plan, prof)
        self._active_plan = plan
        self._run_total = total

        # Remember where this text starts in the editor; the mark rides along
        # if the text is edited mid-run, so progress marks land correctly.
        self._set_mark("km_start", start_index, "left")
        # Text appended at the very end belongs to a full run, not a selection.
        if resume:
            self._set_mark("km_end", "km_resume_end", self.text.mark_gravity("km_resume_end"))
        else:
            self._set_mark("km_end", f"km_start + {len(text)} chars",
                           "left" if selection else "right")
        self._src_map = source_progress(plan)
        self._marked = 0

        self._abort.clear()
        self.type_btn.set_enabled(False)
        self.type_sel_btn.set_enabled(False)
        self.resume_btn.set_enabled(False)
        self.stop_btn.set_enabled(True)
        self.progress.configure(maximum=max(plan.printable_chars, 1), value=0)
        cd = max(0, int(self.countdown.get()))
        stop_on_move = self.stop_on_move.get()
        self._worker = threading.Thread(target=self._run, args=(plan, cd, stop_on_move), daemon=True)
        self._worker.start()

    def _run(self, plan, countdown, stop_on_move) -> None:
        for remaining in range(countdown, 0, -1):
            if self._abort.is_set():
                self._events.put(("done", "Cancelled.", 0))
                return
            self._events.put(("banner", f"Typing in {remaining}...", "#7c3aee"))
            self._events.put(("status", "Click your target window now."))
            time.sleep(1.0)

        # Baseline the cursor now -- *after* you've clicked the target window --
        # so later any physical mouse movement means "stop".
        origin = get_cursor_pos() if stop_on_move else None
        self._events.put(("banner", "Typing...", "#0a7"))
        if stop_on_move:
            self._events.put(("status", "Typing... move the mouse to stop."))

        sink = make_default_sink()

        def should_abort() -> bool:
            if self._abort.is_set():
                return True
            if stop_on_move and mouse_moved(origin):
                self._abort.set()
                return True
            return False

        def on_progress(done, total):
            self._events.put(("progress", done, total))

        sent = 0

        def on_stroke(n):
            nonlocal sent
            sent = n

        try:
            done = run_plan(plan, sink, should_abort=should_abort, on_progress=on_progress,
                            on_stroke=on_stroke)
        except Exception as exc:
            self._events.put(("banner", "", "#7c3aee"))
            self._events.put(("done", f"Error: {exc}", sent))
            return

        self._events.put(("banner", "", "#7c3aee"))
        if self._abort.is_set():
            self._events.put(("done", f"Stopped after {done} chars.", sent))
        else:
            tail = "" if IS_WINDOWS else f"  [simulated] -> {getattr(sink, 'text', '')[:40]!r}"
            self._events.put(("done", f"Done - typed {done} chars.{tail}", sent))

    def _stop(self) -> None:
        self._abort.set()

    # ----- flashing countdown banner --------------------------------------- #
    def _start_flash(self) -> None:
        self.banner_wrap.configure(highlightthickness=5)
        if not self._flashing:
            self._flashing = True
            self._flash_tick()

    def _flash_tick(self) -> None:
        if not self._flashing:
            return
        self._flash_on = not self._flash_on
        if self._flash_on:
            self.banner_wrap.configure(highlightbackground="#10b981", highlightcolor="#10b981")
            self.banner.configure(bg="#d1fae5")
        else:
            self.banner_wrap.configure(highlightbackground="#047857", highlightcolor="#047857")
            self.banner.configure(bg="#6ee7b7")
        self.after(450, self._flash_tick)

    def _stop_flash(self) -> None:
        self._flashing = False
        self.banner_wrap.configure(highlightthickness=0)
        try:
            self.banner.configure(bg=self.banner_wrap.cget("background"))
        except Exception:
            pass

    # ----- event pump ------------------------------------------------------ #
    def _pump(self) -> None:
        try:
            while True:
                evt = self._events.get_nowait()
                kind = evt[0]
                if kind == "banner":
                    self.banner.configure(text=evt[1])
                    if evt[1]:
                        self._start_flash()
                    else:
                        self._stop_flash()
                elif kind == "status":
                    self.status.configure(text=evt[1])
                elif kind == "progress":
                    self.progress.configure(value=evt[1])
                    self._mark_typed(evt[1])
                    self.status.configure(text=f"Typing... {evt[1]}/{evt[2]}")
                elif kind == "done":
                    self._worker = None
                    self._save_resume_point(evt[2])
                    self.type_btn.set_enabled(True)
                    self.stop_btn.set_enabled(False)
                    self._refresh_estimate()   # re-enables Type selection / Resume
                    self.banner.configure(text="")
                    self._stop_flash()
                    msg = evt[1]
                    if self._resume_text():
                        line, col = self.text.index("km_resume").split(".")
                        msg += f" Resume continues from Ln {line}, Col {int(col) + 1}."
                    self.status.configure(text=msg)
        except queue.Empty:
            pass
        self.after(60, self._pump)


def _fmt_duration(secs: float) -> str:
    secs = int(round(secs))
    if secs < 60:
        return f"{secs}s"
    m, s = divmod(secs, 60)
    if m < 60:
        return f"{m}m {s}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def build_panel(parent) -> "KeyboardMePanel":
    """Mount a KeyboardMe panel inside ``parent`` (a tab frame)."""
    panel = KeyboardMePanel(parent)
    panel.pack(fill="both", expand=True)
    return panel


def open_window(master=None) -> None:
    """Standalone: open KeyboardMe in its own window (used by `minux.py keyboardme`)."""
    if tk is None:
        raise RuntimeError("tkinter is not available in this Python build.")
    root = master or tk.Tk()
    root.title("KeyboardMe - Minux PowerToys")
    build_panel(root)
    if master is None:
        root.mainloop()


if __name__ == "__main__":
    open_window()
