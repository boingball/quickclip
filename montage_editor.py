"""Horizontal clip timeline for arranging a QuickClip montage."""
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from quickclip import (Clip, RECORDING_EXTENSIONS, TRANSITIONS, montage_transitions,
                       preview_frame, probe, render_transition_preview)
from ui_theme import DARK, LIGHT


class MontageEditor:
    CARD_WIDTH = 168

    def __init__(self, parent, clips, order, best, intro, overall_transition, overrides,
                 intro_transition, edits, music, music_volume, apply, play, build):
        self.clips = clips
        self.order = list(order)
        self.best = [index for index in best if index in self.order][:3]
        self.overall_transition = overall_transition
        self.overrides = dict(overrides)
        self.intro_transition = intro_transition
        self.edits = dict(edits)
        self.apply = apply
        self.play = play
        self.build = build
        self.current_index = None
        self.cards = {}
        self.card_titles = {}
        self.card_frames = {}
        self.gap_choices = {}
        self.gap_labels = {}
        self.images = {}
        self.intro_image = None
        self.image_queue = Queue()
        self.stop = Event()
        self.preview_dir = TemporaryDirectory(prefix="quickclip-transition-")
        self.preview_number = 0
        self.players = []
        self.drag_source = None
        self.drag_slot = None
        self.drag_ghost = None
        self.drop_marker = None
        self.tooltip = None
        self.tooltip_task = None
        self.intro = tk.StringVar(value=str(intro) if intro else "")
        self.music = tk.StringVar(value=str(music) if music else "")
        self.music_volume = tk.StringVar(value=str(music_volume))
        self.start = tk.StringVar()
        self.end = tk.StringVar()
        self.speed = tk.StringVar(value="1×")
        self.notice = tk.StringVar()

        self.window = window = tk.Toplevel(parent)
        self.placeholder = tk.PhotoImage(master=window, width=160, height=90)
        window.title("Arrange montage")
        window.geometry("1080x690")
        window.minsize(760, 510)
        window.transient(parent)
        window.protocol("WM_DELETE_WINDOW", self.close)
        window.bind("<ButtonRelease-1>", self.drag_end, add="+")
        window.bind("<Escape>", self.cancel_drag, add="+")

        outer = ttk.Frame(window, padding=10)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Choose an opening, then arrange clips left to right. "
                              "Each gap has its own transition.").pack(fill="x", pady=(0, 8))
        intro_row = ttk.Frame(outer)
        intro_row.pack(fill="x", pady=(0, 6))
        ttk.Label(intro_row, text="Intro video").pack(side="left", padx=(0, 8))
        intro_entry = ttk.Entry(intro_row, textvariable=self.intro)
        intro_entry.pack(side="left", fill="x", expand=True)
        intro_entry.bind("<Return>", self.refresh_intro)
        intro_entry.bind("<FocusOut>", self.refresh_intro)
        ttk.Button(intro_row, text="Browse…", command=self.browse_intro).pack(side="left", padx=(6, 0))
        ttk.Button(intro_row, text="Clear", command=self.clear_intro).pack(side="left", padx=(6, 0))

        music_row = ttk.Frame(outer)
        music_row.pack(fill="x", pady=(0, 8))
        ttk.Label(music_row, text="Music track").pack(side="left", padx=(0, 8))
        ttk.Entry(music_row, textvariable=self.music).pack(side="left", fill="x", expand=True)
        ttk.Button(music_row, text="Browse…", command=self.browse_music).pack(side="left", padx=(6, 0))
        ttk.Button(music_row, text="Clear", command=lambda: self.music.set("")).pack(side="left", padx=(6, 0))
        ttk.Label(music_row, text="Volume %").pack(side="left", padx=(12, 4))
        ttk.Spinbox(music_row, from_=0, to=100, width=5, textvariable=self.music_volume).pack(side="left")

        preview = ttk.LabelFrame(outer, text="Selected clip", padding=8)
        preview.pack(fill="x", pady=(0, 8))
        preview_picture = ttk.Frame(preview, width=320, height=180)
        preview_picture.pack(side="left", padx=(0, 12))
        preview_picture.pack_propagate(False)
        self.preview_image = ttk.Label(preview_picture, anchor="center")
        self.preview_image.pack(fill="both", expand=True)
        detail = ttk.Frame(preview)
        detail.pack(side="left", fill="both", expand=True)
        self.preview_title = tk.StringVar(value="Select a clip below")
        ttk.Label(detail, textvariable=self.preview_title, wraplength=560).pack(anchor="w", fill="x")
        timing = ttk.Frame(detail)
        timing.pack(anchor="w", pady=(12, 0))
        ttk.Label(timing, text="In (s)").pack(side="left")
        ttk.Entry(timing, textvariable=self.start, width=9).pack(side="left", padx=(4, 10))
        ttk.Label(timing, text="Out (s)").pack(side="left")
        ttk.Entry(timing, textvariable=self.end, width=9).pack(side="left", padx=(4, 10))
        ttk.Label(timing, text="Speed").pack(side="left")
        ttk.Combobox(timing, textvariable=self.speed, values=("1×", "0.75×", "0.5×", "0.25×"),
                     state="readonly", width=8).pack(side="left", padx=(4, 10))
        ttk.Button(timing, text="Apply timing", command=self.commit_current).pack(side="left")
        controls = ttk.Frame(detail)
        controls.pack(anchor="w", pady=(12, 0))
        ttk.Button(controls, text="Play clip", command=self.play_selected).pack(side="left")
        ttk.Button(controls, text="Toggle opening pick", command=self.toggle_best).pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Move left", command=lambda: self.move(-1)).pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Move right", command=lambda: self.move(1)).pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Remove clip", command=self.remove_selected).pack(side="left", padx=(6, 0))

        heading = ttk.Frame(outer)
        heading.pack(fill="x", pady=(0, 4))
        ttk.Label(heading, text="Timeline · drag clips to reorder").pack(side="left")
        ttk.Label(heading, text=f"Overall transition: {overall_transition} · gap choices override it").pack(
            side="right")
        timeline = ttk.LabelFrame(outer, text="Montage order", padding=(4, 8))
        timeline.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(timeline, height=190, highlightthickness=0,
                                background=ttk.Style(window).lookup("TFrame", "background"))
        self.canvas.pack(fill="both", expand=True)
        scrollbar = ttk.Scrollbar(timeline, orient="horizontal", command=self.canvas.xview)
        scrollbar.pack(fill="x")
        self.canvas.configure(xscrollcommand=scrollbar.set)
        self.track = ttk.Frame(self.canvas)
        self.track_window = self.canvas.create_window((0, 0), window=self.track, anchor="nw")
        self.track.bind("<Configure>", self.update_scrollregion)
        self.canvas.bind("<MouseWheel>", self.scroll_timeline)
        self.canvas.bind("<Shift-MouseWheel>", self.scroll_timeline)

        footer = ttk.Frame(outer)
        footer.pack(fill="x", pady=(8, 0))
        ttk.Label(footer, textvariable=self.notice).pack(side="left")
        ttk.Button(footer, text="Save and build montage", command=lambda: self.save(build=True)).pack(side="right")
        ttk.Button(footer, text="Save order", command=self.save).pack(side="right")
        ttk.Button(footer, text="Cancel", command=self.close).pack(side="right", padx=(0, 6))
        self.clip_menu = tk.Menu(window, tearoff=False)
        self.clip_menu.add_command(label="Move to front", command=lambda: self.move_to("front"))
        self.clip_menu.add_command(label="Move to middle", command=lambda: self.move_to("middle"))
        self.clip_menu.add_command(label="Move to back", command=lambda: self.move_to("back"))
        self.clip_menu.add_separator()
        self.clip_menu.add_command(label="Remove from montage", command=self.remove_selected)
        self.clip_menu.add_command(label="Toggle opening pick", command=self.toggle_best)
        self.render(self.order[0] if self.order else None)
        self.poll_images()
        Thread(target=self.load_images, args=(self.intro.get().strip().strip('"'),), daemon=True).start()

    def update_scrollregion(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def scroll_timeline(self, event):
        self.canvas.xview_scroll(-1 if event.delta > 0 else 1, "units")
        return "break"

    def render(self, selected=None):
        self.order = [index for index in self.order if index in self.best] + [
            index for index in self.order if index not in self.best]
        self.best.sort(key=self.order.index)
        left = self.canvas.xview()[0]
        for child in self.track.winfo_children():
            child.destroy()
        self.cards.clear()
        self.card_titles.clear()
        self.card_frames.clear()
        self.gap_choices.clear()
        self.gap_labels.clear()
        if self.intro.get().strip() and self.order:
            self.make_intro_card()
            self.make_gap(None, self.order[0])
        for position, index in enumerate(self.order, 1):
            self.make_clip_card(index, position)
            if position < len(self.order):
                self.make_gap(index, self.order[position])
        self.track.update_idletasks()
        self.update_scrollregion()
        self.canvas.xview_moveto(left)
        if self.order:
            self.select_clip(selected if selected in self.order else self.order[0], commit=False)
        else:
            self.current_index = None
            self.preview_title.set("No clips in this montage")
            self.preview_image.configure(image="", text="")
            self.start.set("")
            self.end.set("")

    def make_intro_card(self):
        card = tk.Frame(self.track, width=self.CARD_WIDTH, height=172, background="#3a4555", padx=2, pady=2)
        card.pack(side="left", padx=2)
        card.pack_propagate(False)
        frame = tk.Label(card, text="INTRO", image=self.intro_image or self.placeholder, compound="center",
                         width=160, height=90, background="#19212e", foreground="white")
        frame.pack(pady=(12, 3))
        tk.Label(card, text=Path(self.intro.get().strip().strip('"')).name[:24],
                 background="#3a4555", foreground="white").pack()
        tk.Label(card, text="Plays first", background="#3a4555", foreground="#b7d2ff").pack()
        self.bind_hover(card, None)
        self.bind_hover(frame, None)

    def make_clip_card(self, index, position):
        source, clip = self.clips[index]
        colour = "#5998dc" if index == self.current_index else "#465165"
        card = tk.Frame(self.track, width=self.CARD_WIDTH, height=172, background=colour, padx=2, pady=2)
        card.pack(side="left", padx=2)
        card.pack_propagate(False)
        label = tk.Label(card, image=self.images.get(index, self.placeholder), width=160, height=90,
                         background="#19212e")
        label.pack(pady=(12, 3))
        title = tk.Label(card, text=f"{position}. {source.name[:20]}", background=colour,
                         foreground="white", anchor="w")
        title.pack(fill="x")
        start, end, speed = self.edits.get(index, (clip.start, clip.end, 1.0))
        subtitle = tk.Label(card, text=f"{start:.1f}–{end:.1f}s · {speed:g}×" +
                            (" · ★ opening" if index in self.best else ""),
                            background=colour, foreground="#d5e4f6", anchor="w")
        subtitle.pack(fill="x")
        self.cards[index] = card
        self.card_frames[index] = label
        self.card_titles[index] = subtitle
        for widget in (card, label, title, subtitle):
            widget.bind("<ButtonPress-1>", lambda event, item=index: self.card_press(event, item))
            widget.bind("<Double-Button-1>", lambda event, item=index: self.preview_clip(item))
            widget.bind("<B1-Motion>", self.drag_motion)
            widget.bind("<Button-3>", lambda event, item=index: self.show_clip_menu(event, item))
            self.bind_hover(widget, index)
            widget.bind("<MouseWheel>", self.scroll_timeline)

    def make_gap(self, left, right):
        gap = ttk.Frame(self.track, width=79, height=172)
        gap.pack(side="left", padx=1)
        gap.pack_propagate(False)
        current = self.intro_transition if left is None else self.overrides.get(left)
        choice = tk.StringVar(value=current or "Overall")
        controls = ttk.Frame(gap)
        controls.pack(anchor="center")
        selector = tk.Menubutton(controls, text="✦▾", width=3, relief="raised", indicatoron=False,
                                 cursor="hand2")
        selector.pack(side="left")
        menu = tk.Menu(selector, tearoff=False)
        menu.add_radiobutton(label=f"Use overall ({self.overall_transition})", variable=choice,
                             value="Overall", command=lambda key=left, var=choice: self.set_transition(key, var.get()))
        menu.add_separator()
        for effect in TRANSITIONS:
            menu.add_radiobutton(label=effect, variable=choice, value=effect,
                                 command=lambda key=left, var=choice: self.set_transition(key, var.get()))
        selector.configure(menu=menu)
        ttk.Button(controls, text="▶", width=2, command=lambda key=left: self.preview_cut(key)).pack(side="left")
        label = ttk.Label(gap, text=current or self.overall_transition, anchor="center", wraplength=76)
        label.pack(fill="x", pady=(2, 0))
        ttk.Label(gap, text="━━▶", anchor="center").pack(fill="x", pady=(27, 0))
        self.gap_choices[left] = choice
        self.gap_labels[left] = label
        for widget in (gap, selector, label):
            widget.bind("<Enter>", lambda event, key=left, other=right: self.schedule_gap_tooltip(event, key, other))
            widget.bind("<Leave>", lambda _event: self.hide_tooltip())

    def bind_hover(self, widget, index):
        widget.bind("<Enter>", lambda event, item=index: self.schedule_tooltip(event, item))
        widget.bind("<Leave>", lambda _event: self.hide_tooltip())

    def schedule_tooltip(self, event, index):
        self.hide_tooltip()
        x, y = event.x_root + 12, event.y_root + 18
        self.tooltip_task = self.window.after(350, lambda: self.show_tooltip(x, y, index))

    def schedule_gap_tooltip(self, event, left, right):
        self.hide_tooltip()
        x, y = event.x_root + 12, event.y_root + 18
        self.tooltip_task = self.window.after(350, lambda: self.show_gap_tooltip(x, y, left, right))

    def show_gap_tooltip(self, x, y, left, right):
        before = "Intro" if left is None else self.clips[left][0].name
        after = self.clips[right][0].name
        effect = self.intro_transition if left is None else self.overrides.get(left)
        description = effect or f"Overall ({self.overall_transition})"
        self.show_text_tooltip(x, y, f"{before} → {after}",
                               f"Transition: {description}\n✦ changes it · ▶ previews the cut")

    def show_tooltip(self, x, y, index):
        if index is None:
            name = Path(self.intro.get().strip().strip('"')).name
            details = "Intro video"
        else:
            source, clip = self.clips[index]
            name = source.name
            start, end, speed = self.edits.get(index, (clip.start, clip.end, 1.0))
            reasons = ", ".join(clip.reasons) or "No extra detection details"
            details = f"{start:.2f}–{end:.2f}s · {speed:g}× · {reasons}"
        self.show_text_tooltip(x, y, name, details)

    def show_text_tooltip(self, x, y, name, details):
        self.tooltip_task = None
        self.tooltip = tip = tk.Toplevel(self.window)
        tip.overrideredirect(True)
        tip.attributes("-topmost", True)
        tip.geometry(f"+{x}+{y}")
        colors = DARK if getattr(self.window.master, "quickclip_dark", False) else LIGHT
        label = tk.Label(tip, text=f"{name}\n{details}", justify="left", background=colors["surface"],
                         foreground=colors["fg"], relief="solid", borderwidth=1, padx=7, pady=5,
                         wraplength=460)
        label.pack()

    def hide_tooltip(self):
        if self.tooltip_task is not None:
            self.window.after_cancel(self.tooltip_task)
            self.tooltip_task = None
        if self.tooltip is not None:
            self.tooltip.destroy()
            self.tooltip = None

    def card_press(self, event, index):
        if not self.select_clip(index):
            return
        self.drag_source = index
        self.drag_x = event.x_root
        self.drag_slot = None

    def show_clip_menu(self, event, index):
        if not self.select_clip(index):
            return
        try:
            self.clip_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.clip_menu.grab_release()

    def preview_clip(self, index):
        self.cancel_drag()
        if self.select_clip(index):
            self.play_selected()
        return "break"

    def drag_motion(self, event):
        index = self.drag_source
        if index is None or index not in self.order:
            return
        if self.drag_ghost is None:
            if abs(event.x_root - self.drag_x) < 8:
                return
            self.hide_tooltip()
            self.drag_ghost = ghost = tk.Toplevel(self.window)
            ghost.overrideredirect(True)
            ghost.attributes("-topmost", True)
            try:
                ghost.attributes("-alpha", .85)
            except tk.TclError:
                pass
            thumbnail = self.images.get(index)
            label = tk.Label(ghost, image=thumbnail, text=self.clips[index][0].name[:22],
                             compound="top", background="#27466e", foreground="white", padx=4, pady=4)
            label.pack()
            self.drop_marker = tk.Frame(self.canvas, background="#ffce48", width=4)
        self.drag_ghost.geometry(f"+{event.x_root + 15}+{event.y_root + 15}")
        canvas_left = self.canvas.winfo_rootx()
        canvas_right = canvas_left + self.canvas.winfo_width()
        if canvas_left <= event.x_root <= canvas_left + 24:
            self.canvas.xview_scroll(-1, "units")
        elif canvas_right - 24 <= event.x_root <= canvas_right:
            self.canvas.xview_scroll(1, "units")
        remaining = [item for item in self.order if item != index]
        if not remaining:
            slot = 0
            position = self.cards[index].winfo_rootx()
        else:
            slot = sum(event.x_root > self.cards[item].winfo_rootx() + self.cards[item].winfo_width() / 2
                       for item in remaining)
            opening_count = sum(item in self.best for item in remaining)
            slot = min(slot, opening_count) if index in self.best else max(slot, opening_count)
            if slot == 0:
                position = self.cards[remaining[0]].winfo_rootx() - 4
            elif slot == len(remaining):
                last = self.cards[remaining[-1]]
                position = last.winfo_rootx() + last.winfo_width() + 4
            else:
                before = self.cards[remaining[slot - 1]]
                after = self.cards[remaining[slot]]
                position = (before.winfo_rootx() + before.winfo_width() + after.winfo_rootx()) / 2
        self.drag_slot = slot
        self.drop_marker.place(x=round(position - canvas_left - 2), y=0, height=172)
        self.drop_marker.lift()

    def cancel_drag(self, _event=None):
        self.drag_source = None
        self.drag_slot = None
        if self.drag_ghost is not None:
            self.drag_ghost.destroy()
            self.drag_ghost = None
        if self.drop_marker is not None:
            self.drop_marker.destroy()
            self.drop_marker = None

    def drag_end(self, _event):
        index = self.drag_source
        slot = self.drag_slot
        self.cancel_drag()
        if index is None or slot is None or not self.commit_current():
            return
        self.order.remove(index)
        self.order.insert(slot, index)
        self.render(index)

    def selected(self):
        return self.current_index

    def select_clip(self, index, *, commit=True):
        if index is None:
            return True
        if commit and index != self.current_index and not self.commit_current():
            return False
        self.current_index = index
        for item, card in self.cards.items():
            colour = "#5998dc" if item == index else "#465165"
            card.configure(background=colour)
            for child in card.winfo_children()[1:]:
                child.configure(background=colour)
        source, original = self.clips[index]
        start, end, speed = self.edits.get(index, (original.start, original.end, 1.0))
        self.start.set(f"{start:.3f}")
        self.end.set(f"{end:.3f}")
        self.speed.set(f"{speed:g}×")
        self.preview_title.set(f"{source.name}\n{start:.2f}–{end:.2f}s · {speed:g}×\n" +
                               (", ".join(original.reasons) or "Detected clip"))
        self.show_selected_image(index)
        self.hide_tooltip()
        return True

    def show_selected_image(self, index):
        image = self.images.get(index)
        if image is None:
            self.preview_image.configure(image="", text="Loading kill frame…")
        else:
            enlarged = image.zoom(2, 2)
            self.preview_image.image = enlarged
            self.preview_image.configure(image=enlarged, text="")

    def move(self, direction):
        if not self.commit_current():
            return
        index = self.selected()
        if index is None:
            return
        old = self.order.index(index)
        new = old + direction
        if 0 <= new < len(self.order) and (index in self.best) == (self.order[new] in self.best):
            self.order.pop(old)
            self.order.insert(new, index)
            self.render(index)

    def move_to(self, destination):
        if not self.commit_current():
            return
        index = self.selected()
        if index is None:
            return
        self.order.remove(index)
        if destination == "front":
            # Opening picks keep their place. "Front" means the first regular clip
            # unless the selected clip is itself an opening pick.
            slot = 0 if index in self.best else len(self.best)
            self.order.insert(slot, index)
        else:
            if index in self.best:
                self.best.remove(index)
            slot = max(len(self.order) // 2, len(self.best)) if destination == "middle" else len(self.order)
            self.order.insert(slot, index)
        self.render(index)
        self.notice.set(f"Moved clip to {destination}: {self.clips[index][0].name}")

    def toggle_best(self):
        if not self.commit_current():
            return
        index = self.selected()
        if index is None:
            return
        if index in self.best:
            self.best.remove(index)
        elif len(self.best) == 3:
            messagebox.showinfo("QuickClip", "Choose at most three opening clips.", parent=self.window)
            return
        else:
            self.best.append(index)
            self.order.remove(index)
            self.order.insert(len(self.best) - 1, index)
        self.render(index)

    def remove_selected(self):
        index = self.selected()
        if index is None or not self.commit_current():
            return
        position = self.order.index(index)
        if position > 0:
            self.overrides.pop(self.order[position - 1], None)
        self.overrides.pop(index, None)
        self.edits.pop(index, None)
        if index in self.best:
            self.best.remove(index)
        self.order.remove(index)
        self.current_index = None
        self.cancel_drag()
        self.render(self.order[min(position, len(self.order) - 1)] if self.order else None)
        self.notice.set(f"Removed clip from montage: {self.clips[index][0].name}")

    def edited_clip(self, index):
        _, original = self.clips[index]
        start, end, _ = self.edits.get(index, (original.start, original.end, 1.0))
        return Clip(start, end, original.reasons,
                    tuple((time, reason) for time, reason in original.cues if start <= time <= end))

    def commit_current(self):
        index = self.current_index
        if index is None:
            return True
        original = self.clips[index][1]
        try:
            start, end = float(self.start.get()), float(self.end.get())
            speed = float(self.speed.get().removesuffix("×"))
            if not original.start <= start < end <= original.end or speed not in (.25, .5, .75, 1.0):
                raise ValueError
        except ValueError:
            messagebox.showerror("QuickClip", f"Keep in/out within {original.start:.2f}–{original.end:.2f}s, "
                                 "with out after in and a listed speed.", parent=self.window)
            return False
        if (start, end, speed) == (original.start, original.end, 1.0):
            self.edits.pop(index, None)
        else:
            self.edits[index] = (start, end, speed)
        if index in self.card_titles:
            self.card_titles[index].configure(text=f"{start:.1f}–{end:.1f}s · {speed:g}×" +
                                               (" · ★ opening" if index in self.best else ""))
        return True

    def set_transition(self, left, value):
        selected = None if value == "Overall" else value
        if left is None:
            self.intro_transition = selected
        elif selected is None:
            self.overrides.pop(left, None)
        else:
            self.overrides[left] = selected
        if left in self.gap_labels:
            self.gap_labels[left].configure(text=selected or self.overall_transition)

    def preview_cut(self, left):
        if not self.commit_current() or not self.order:
            return
        if left is None:
            intro = Path(self.intro.get().strip().strip('"')) if self.intro.get().strip() else None
            if intro is None or not intro.is_file():
                self.notice.set("Choose an intro video first.")
                return
            try:
                left_clip = Clip(0, probe(intro).duration, ())
            except (OSError, RuntimeError, ValueError) as error:
                messagebox.showerror("QuickClip", str(error), parent=self.window)
                return
            left_source = intro
            right = self.order[0]
            effect = self.intro_transition or self.overall_transition
        else:
            position = self.order.index(left)
            if position == len(self.order) - 1:
                return
            right = self.order[position + 1]
            left_source = self.clips[left][0]
            left_clip = self.edited_clip(left)
            effect = self.overrides.get(left) or self.overall_transition
        self.start_preview(left_source, left_clip, self.clips[right][0], self.edited_clip(right), effect)

    def start_preview(self, left_source, left_clip, right_source, right_clip, effect):
        if shutil.which("ffmpeg") is None or shutil.which("ffplay") is None:
            messagebox.showerror("QuickClip", "Install ffmpeg and ffplay to preview transitions.",
                                 parent=self.window)
            return
        if effect == "Random":
            effect = montage_transitions("Random", 1, f"{left_source}:{right_source}")[0]
        self.preview_number += 1
        destination = Path(self.preview_dir.name) / f"cut-{self.preview_number}.mkv"
        self.notice.set(f"Rendering {effect} preview…")

        def worker():
            try:
                render_transition_preview(left_source, left_clip, right_source, right_clip, effect, destination)
            except (OSError, RuntimeError, ValueError) as error:
                self.image_queue.put(("preview_error", str(error)))
            else:
                self.image_queue.put(("preview", destination, effect))

        Thread(target=worker, daemon=True).start()

    def browse_intro(self):
        patterns = " ".join(f"*{extension}" for extension in RECORDING_EXTENSIONS)
        name = filedialog.askopenfilename(parent=self.window,
                                          filetypes=[("Videos", patterns), ("All files", "*")])
        if name:
            if not self.commit_current():
                return
            self.intro.set(name)
            self.render(self.selected())
            Thread(target=self.load_intro_image, args=(Path(name),), daemon=True).start()

    def refresh_intro(self, _event=None):
        if self.commit_current():
            self.render(self.selected())
            source = self.intro.get().strip().strip('"')
            if source:
                Thread(target=self.load_intro_image, args=(Path(source),), daemon=True).start()

    def clear_intro(self):
        if not self.commit_current():
            return
        self.intro.set("")
        self.intro_transition = None
        self.intro_image = None
        self.render(self.selected())

    def browse_music(self):
        name = filedialog.askopenfilename(parent=self.window, filetypes=[
            ("Audio", "*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.opus *.wma"), ("All files", "*")])
        if name:
            self.music.set(name)

    def play_selected(self):
        if not self.commit_current():
            return
        index = self.selected()
        if index is not None:
            self.play(index, self.edited_clip(index), self.edits.get(index, (0, 0, 1.0))[2])

    def save(self, *, build=False):
        if not self.commit_current():
            return
        if build and not self.order:
            messagebox.showerror("QuickClip", "Keep at least one clip to build a montage.", parent=self.window)
            return
        intro = Path(self.intro.get().strip().strip('"')) if self.intro.get().strip() else None
        if intro and not intro.is_file():
            messagebox.showerror("QuickClip", "Choose an existing intro video.", parent=self.window)
            return
        music = Path(self.music.get().strip().strip('"')) if self.music.get().strip() else None
        if music and not music.is_file():
            messagebox.showerror("QuickClip", "Choose an existing music file.", parent=self.window)
            return
        try:
            volume = int(self.music_volume.get())
            if not 0 <= volume <= 100:
                raise ValueError
        except ValueError:
            messagebox.showerror("QuickClip", "Set music volume from 0 to 100%.", parent=self.window)
            return
        self.apply(self.order, self.best, intro, self.overrides,
                   self.intro_transition if intro else None, self.edits, music, volume)
        self.close()
        if build:
            self.build()

    def close(self):
        self.stop.set()
        self.cancel_drag()
        self.hide_tooltip()
        for player in self.players:
            if player.poll() is None:
                player.terminate()
        self.preview_dir.cleanup()
        self.window.destroy()

    def load_intro_image(self, source):
        if shutil.which("ffmpeg") is None:
            return
        try:
            data = self.frame_image(source, .5)
        except (OSError, RuntimeError):
            return
        self.image_queue.put(("intro_image", source, data))

    def load_images(self, intro_source):
        if shutil.which("ffmpeg") is None:
            return
        if intro_source:
            self.load_intro_image(Path(intro_source))
        for index in list(self.order):
            if self.stop.is_set():
                break
            source, clip = self.clips[index]
            time = clip.cues[0][0] if clip.cues else (clip.start + clip.end) / 2
            try:
                data = self.frame_image(source, time)
            except (OSError, RuntimeError):
                continue
            self.image_queue.put(("image", index, data))

    @staticmethod
    def frame_image(source, time):
        return preview_frame(source, time)

    def poll_images(self):
        if self.stop.is_set():
            return
        try:
            while True:
                event = self.image_queue.get_nowait()
                if event[0] == "image":
                    _, index, data = event
                    self.images[index] = tk.PhotoImage(master=self.window, data=data, format="PPM")
                    if index in self.card_frames:
                        self.card_frames[index].configure(image=self.images[index])
                    if index == self.selected():
                        self.show_selected_image(index)
                elif event[0] == "intro_image":
                    _, source, data = event
                    if str(source) == self.intro.get().strip().strip('"') and not self.stop.is_set():
                        self.intro_image = tk.PhotoImage(master=self.window, data=data, format="PPM")
                        self.render(self.selected())
                elif event[0] == "preview":
                    _, destination, effect = event
                    self.notice.set(f"Preview: {effect}")
                    self.players.append(subprocess.Popen(["ffplay", "-autoexit", "-loglevel", "error",
                                                           str(destination)], stdin=subprocess.DEVNULL))
                elif event[0] == "preview_error":
                    self.notice.set("Preview failed.")
                    messagebox.showerror("QuickClip", event[1], parent=self.window)
        except Empty:
            pass
        self.window.after(100, self.poll_images)
