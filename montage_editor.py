"""Visual ordering window for a QuickClip montage."""
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from quickclip import (Clip, RECORDING_EXTENSIONS, TRANSITIONS, montage_transitions,
                       probe, render_transition_preview, run)


class MontageEditor:
    def __init__(self, parent, clips, order, best, intro, overall_transition, overrides,
                 intro_transition, edits, music, music_volume, apply, play):
        self.clips = clips
        self.order = list(order)
        self.best = [index for index in best if index in self.order][:3]
        self.apply = apply
        self.play = play
        self.overall_transition = overall_transition
        self.overrides = dict(overrides)
        self.intro_transition = intro_transition
        self.edits = dict(edits)
        self.current_index = None
        self.preview_dir = TemporaryDirectory(prefix="quickclip-transition-")
        self.preview_number = 0
        self.players = []
        self.images = {}
        self.image_queue = Queue()
        self.stop = Event()
        self.intro = tk.StringVar(value=str(intro) if intro else "")
        self.music = tk.StringVar(value=str(music) if music else "")
        self.music_volume = tk.StringVar(value=str(music_volume))
        self.transition = tk.StringVar(value="Use overall")
        self.intro_effect = tk.StringVar(value=intro_transition or "Use overall")
        self.start = tk.StringVar()
        self.end = tk.StringVar()
        self.speed = tk.StringVar(value="1×")
        self.notice = tk.StringVar()
        self.window = window = tk.Toplevel(parent)
        window.title("Arrange montage")
        window.geometry("950x760")
        window.minsize(720, 520)
        window.transient(parent)
        window.protocol("WM_DELETE_WINDOW", self.close)

        outer = ttk.Frame(window, padding=10)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Montage timeline · drag clips or use Move up/down. Mark up to three opening picks.").pack(
            fill="x", pady=(0, 8))
        intro_row = ttk.Frame(outer)
        intro_row.pack(fill="x", pady=(0, 8))
        ttk.Label(intro_row, text="Intro video").pack(side="left", padx=(0, 8))
        ttk.Entry(intro_row, textvariable=self.intro).pack(side="left", fill="x", expand=True)
        ttk.Button(intro_row, text="Browse…", command=self.browse_intro).pack(side="left", padx=(6, 0))
        ttk.Button(intro_row, text="Clear", command=lambda: self.intro.set("")).pack(side="left", padx=(6, 0))
        intro_effect_row = ttk.Frame(outer)
        intro_effect_row.pack(fill="x", pady=(0, 8))
        ttk.Label(intro_effect_row, text="Intro → first clip").pack(side="left", padx=(0, 8))
        ttk.Combobox(intro_effect_row, textvariable=self.intro_effect,
                     values=("Use overall", *TRANSITIONS), state="readonly", width=18).pack(side="left")
        ttk.Button(intro_effect_row, text="Preview intro cut", command=self.preview_intro_cut).pack(
            side="left", padx=(6, 0))
        music_row = ttk.Frame(outer)
        music_row.pack(fill="x", pady=(0, 8))
        ttk.Label(music_row, text="Music track").pack(side="left", padx=(0, 8))
        ttk.Entry(music_row, textvariable=self.music).pack(side="left", fill="x", expand=True)
        ttk.Button(music_row, text="Browse…", command=self.browse_music).pack(side="left", padx=(6, 0))
        ttk.Button(music_row, text="Clear", command=lambda: self.music.set("")).pack(side="left", padx=(6, 0))
        ttk.Label(music_row, text="Volume %").pack(side="left", padx=(12, 4))
        ttk.Spinbox(music_row, from_=0, to=100, width=5, textvariable=self.music_volume).pack(side="left")

        timeline = ttk.Frame(outer)
        timeline.pack(fill="both", expand=True)
        timeline.rowconfigure(0, weight=1)
        timeline.columnconfigure(0, weight=1)
        style = ttk.Style(window)
        style.configure("MontageTimeline.Treeview", rowheight=94)
        self.table = ttk.Treeview(timeline, columns=("position", "clip", "transition", "details"),
                                  show="tree headings", style="MontageTimeline.Treeview", selectmode="browse")
        self.table.heading("#0", text="Kill frame")
        self.table.heading("position", text="#")
        self.table.heading("clip", text="Recording / time")
        self.table.heading("transition", text="To next clip")
        self.table.heading("details", text="Detected")
        self.table.column("#0", width=170, stretch=False)
        self.table.column("position", width=82, stretch=False, anchor="center")
        self.table.column("clip", width=260)
        self.table.column("transition", width=128, stretch=False)
        self.table.column("details", width=250)
        self.table.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(timeline, orient="vertical", command=self.table.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.table.configure(yscrollcommand=scroll.set)
        self.table.bind("<ButtonPress-1>", self.drag_start)
        self.table.bind("<ButtonRelease-1>", self.drag_end)
        self.table.bind("<Double-1>", lambda _: self.play_selected())
        self.table.bind("<<TreeviewSelect>>", self.selection_changed)
        edit = ttk.Frame(outer)
        edit.pack(fill="x", pady=(8, 0))
        ttk.Label(edit, text="Selected clip: in").pack(side="left")
        ttk.Entry(edit, textvariable=self.start, width=9).pack(side="left", padx=(4, 8))
        ttk.Label(edit, text="out").pack(side="left")
        ttk.Entry(edit, textvariable=self.end, width=9).pack(side="left", padx=(4, 8))
        ttk.Label(edit, text="Speed").pack(side="left")
        ttk.Combobox(edit, textvariable=self.speed, values=("1×", "0.75×", "0.5×", "0.25×"),
                     state="readonly", width=8).pack(side="left", padx=(4, 8))
        ttk.Button(edit, text="Apply clip timing", command=self.commit_current).pack(side="left")
        effect = ttk.Frame(outer)
        effect.pack(fill="x", pady=(8, 0))
        ttk.Label(effect, text="Cut after selected clip").pack(side="left", padx=(0, 8))
        self.effect_choice = ttk.Combobox(effect, textvariable=self.transition,
                                          values=("Use overall", *TRANSITIONS), state="readonly", width=18)
        self.effect_choice.pack(side="left")
        self.effect_choice.bind("<<ComboboxSelected>>", self.set_transition)
        ttk.Button(effect, text="Preview this cut", command=self.preview_selected_cut).pack(
            side="left", padx=(6, 0))
        ttk.Label(effect, text=f"Overall: {overall_transition}").pack(side="left", padx=(12, 0))
        ttk.Label(effect, textvariable=self.notice).pack(side="left", padx=(12, 0))
        controls = ttk.Frame(outer)
        controls.pack(fill="x", pady=(8, 0))
        ttk.Button(controls, text="Opening pick / remove", command=self.toggle_best).pack(side="left")
        ttk.Button(controls, text="Move up", command=lambda: self.move(-1)).pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Move down", command=lambda: self.move(1)).pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Play clip", command=self.play_selected).pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Save order", command=self.save).pack(side="right")
        ttk.Button(controls, text="Cancel", command=self.close).pack(side="right", padx=(0, 6))
        self.render()
        if self.order:
            self.table.selection_set(str(self.order[0]))
            self.selection_changed()
        self.poll_images()
        Thread(target=self.load_images, daemon=True).start()

    def render(self, selected=None):
        self.order = [index for index in self.order if index in self.best] + [
            index for index in self.order if index not in self.best]
        self.best.sort(key=self.order.index)
        top = self.table.yview()[0] if self.table.get_children() else 0
        self.table.delete(*self.table.get_children())
        for position, index in enumerate(self.order, 1):
            source, clip = self.clips[index]
            details = ", ".join(reason for reason in clip.reasons
                                if reason.startswith(("Weapon: ", "Target: ", "Award: ", "Kills: ")))
            label = f"Opening {self.best.index(index) + 1}" if index in self.best else str(position)
            effect = (self.overrides.get(index) or self.overall_transition) if position < len(self.order) else "—"
            self.table.insert("", "end", iid=str(index), image=self.images.get(index, ""),
                              values=(label, f"{source.name}  ·  {clip.start:.1f}–{clip.end:.1f}s",
                                      effect, details))
        self.table.yview_moveto(top)
        if selected is not None:
            self.table.selection_set(str(selected))
            self.table.focus(str(selected))
            self.table.see(str(selected))
            self.current_index = None
            self.selection_changed()

    def selected(self):
        selection = self.table.selection()
        return int(selection[0]) if selection else None

    def move(self, direction):
        if not self.commit_current():
            return
        index = self.selected()
        if index is None:
            return
        old = self.order.index(index)
        new = old + direction
        if 0 <= new < len(self.order):
            self.order.pop(old)
            self.order.insert(new, index)
            self.best.sort(key=self.order.index)
            self.render(index)

    def drag_start(self, event):
        self.dragged = self.table.identify_row(event.y)

    def drag_end(self, event):
        target = self.table.identify_row(event.y)
        dragged = getattr(self, "dragged", "")
        if dragged and target and dragged != target:
            if not self.commit_current():
                return
            index = int(dragged)
            self.order.remove(index)
            self.order.insert(self.order.index(int(target)), index)
            self.best.sort(key=self.order.index)
            self.render(index)
        self.dragged = ""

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

    def browse_intro(self):
        patterns = " ".join(f"*{extension}" for extension in RECORDING_EXTENSIONS)
        name = filedialog.askopenfilename(parent=self.window,
                                          filetypes=[("Videos", patterns), ("All files", "*")])
        if name:
            self.intro.set(name)

    def play_selected(self):
        if not self.commit_current():
            return
        index = self.selected()
        if index is not None:
            self.play(index, self.edited_clip(index), self.edits.get(index, (0, 0, 1.0))[2])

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
        self.edits[index] = (start, end, speed)
        if self.table.exists(str(index)):
            source = self.clips[index][0]
            self.table.set(str(index), "clip", f"{source.name}  ·  {start:.1f}–{end:.1f}s  ·  {speed:g}×")
        return True

    def selection_changed(self, _event=None):
        index = self.selected()
        if index is None or index == self.current_index:
            return
        if not self.commit_current():
            if self.current_index is not None:
                self.table.selection_set(str(self.current_index))
            return
        self.current_index = index
        source, original = self.clips[index]
        start, end, speed = self.edits.get(index, (original.start, original.end, 1.0))
        self.start.set(f"{start:.3f}")
        self.end.set(f"{end:.3f}")
        self.speed.set(f"{speed:g}×")
        self.transition.set(self.overrides.get(index) or "Use overall")
        self.effect_choice.configure(state="readonly" if index != self.order[-1] else "disabled")
        self.notice.set("")

    def set_transition(self, _event=None):
        index = self.selected()
        if index is None or index == self.order[-1]:
            return
        value = self.transition.get()
        if value == "Use overall":
            self.overrides.pop(index, None)
        else:
            self.overrides[index] = value
        self.table.set(str(index), "transition", self.overrides.get(index) or self.overall_transition)

    def preview_selected_cut(self):
        if not self.commit_current():
            return
        index = self.selected()
        if index is None or index == self.order[-1]:
            self.notice.set("Select a clip with a following clip.")
            return
        next_index = self.order[self.order.index(index) + 1]
        left_source = self.clips[index][0]
        right_source = self.clips[next_index][0]
        self.start_preview(left_source, self.edited_clip(index), right_source,
                           self.edited_clip(next_index), self.overrides.get(index) or self.overall_transition)

    def preview_intro_cut(self):
        if not self.commit_current():
            return
        intro = Path(self.intro.get().strip().strip('"')) if self.intro.get().strip() else None
        if intro is None or not intro.is_file() or not self.order:
            self.notice.set("Choose an intro and at least one clip.")
            return
        try:
            intro_clip = Clip(0, probe(intro).duration, ())
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("QuickClip", str(error), parent=self.window)
            return
        first = self.order[0]
        effect = self.intro_effect.get()
        self.start_preview(intro, intro_clip, self.clips[first][0], self.edited_clip(first),
                           self.overall_transition if effect == "Use overall" else effect)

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

    def browse_music(self):
        name = filedialog.askopenfilename(parent=self.window, filetypes=[
            ("Audio", "*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.opus *.wma"), ("All files", "*")])
        if name:
            self.music.set(name)

    def save(self):
        if not self.commit_current():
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
        intro_effect = self.intro_effect.get()
        self.apply(self.order, self.best, intro, self.overrides,
                   None if intro_effect == "Use overall" else intro_effect,
                   self.edits, music, volume)
        self.close()

    def close(self):
        self.stop.set()
        for player in self.players:
            if player.poll() is None:
                player.terminate()
        self.preview_dir.cleanup()
        self.window.destroy()

    def load_images(self):
        if shutil.which("ffmpeg") is None:
            return
        for index in self.order:
            if self.stop.is_set():
                break
            source, clip = self.clips[index]
            time = clip.cues[0][0] if clip.cues else (clip.start + clip.end) / 2
            try:
                data = run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{time:.3f}",
                            "-filter_threads", "1", "-threads:v", "1", "-i", str(source),
                            "-map", "0:V:0", "-frames:v", "1",
                            "-vf", "scale=160:90:force_original_aspect_ratio=decrease,"
                                   "pad=160:90:(ow-iw)/2:(oh-ih)/2", "-c:v", "ppm", "-f", "image2pipe", "pipe:1"])
            except (OSError, RuntimeError):
                continue
            self.image_queue.put(("image", index, data))

    def poll_images(self):
        if self.stop.is_set():
            return
        try:
            while True:
                event = self.image_queue.get_nowait()
                if event[0] == "image":
                    _, index, data = event
                    self.images[index] = tk.PhotoImage(master=self.window, data=data, format="PPM")
                    if self.table.exists(str(index)):
                        self.table.item(str(index), image=self.images[index])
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
