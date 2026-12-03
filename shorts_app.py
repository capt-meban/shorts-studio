"""Shorts Studio: one window for the whole history-Shorts pipeline.

1  Choose a story (Agent 1)   ->   2  Make the clips in Gemini   ->   3  Make the video and post (Agent 2)
Keep this file in the same folder as agent1_strategist.py and agent2_publisher.py.
"""
import json
import os
import queue
import re
import subprocess
import sys
import threading
import traceback
import webbrowser
from pathlib import Path

import tkinter as tk
from tkinter import messagebox, ttk

APP_DIR = Path(__file__).resolve().parent
os.chdir(APP_DIR)  # .env, token.json, client_secret.json and projects\ are all found from here
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

LOG_FILE = APP_DIR / "app_log.txt"
EVENTS: "queue.Queue" = queue.Queue()

FONT = "Segoe UI"
PAL = dict(
    bg="#0d1220", side="#090d18", panel="#131a2c", card="#1a2238", card2="#232d4a", line="#2c3858",
    text="#eaf0ff", muted="#97a4c6", accent="#4f8cff", accent_hover="#3f78e6", accent_dark="#1d3263",
    ok="#35c88a", warn="#ffb454", bad="#ff6b6b", disabled="#232b43", disabled_text="#69759a",
)


class QueueWriter:
    """Catches everything the agents print and sends it to the details box."""

    encoding = "utf-8"

    def write(self, text):
        if text:
            EVENTS.put(("log", text))
        return len(text or "")

    def flush(self):
        pass

    def isatty(self):
        return False


def open_path(path: Path):
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # noqa
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as e:
        messagebox.showerror("Could not open", f"{path}\n\n{e}")


def latest_project_dir():
    projects = sorted(p for p in (APP_DIR / "projects").glob("short_*") if (p / "package.json").exists())
    return projects[-1] if projects else None


def list_clips(project_dir: Path):
    raw = project_dir / "raw_clips"
    if not raw.exists():
        return []
    return sorted(raw.glob("*.mp4"), key=lambda p: p.stat().st_mtime)


def friendly_error(trace: str) -> str:
    last = trace.strip().splitlines()[-1]
    low = trace.lower()
    if "make_client" in low or "has no attribute" in low:
        return ("One of your program files is an old version.\n\nCopy the newest agent1_strategist.py and "
                "agent2_publisher.py into this folder and start the app again.")
    if "gemini_api_key" in low:
        return "The Gemini key is missing. Add a line GEMINI_API_KEY=your_key to the .env file."
    if "client_secret" in low:
        return "client_secret.json was not found in this folder."
    if "all models failed" in low or "503" in low or "unavailable" in low:
        return "Gemini is busy right now. Wait a minute and try again."
    if "voice" in low and ("failed" in low or "connection" in low):
        return "The voice service did not answer. Check your internet, then try again."
    return last


# --------------------------------------------------------------------------- widgets
class FlatButton(tk.Label):
    STYLES = {
        "primary": dict(bg=PAL["accent"], hover=PAL["accent_hover"], fg="#ffffff"),
        "secondary": dict(bg=PAL["card2"], hover=PAL["line"], fg=PAL["text"]),
        "success": dict(bg=PAL["ok"], hover="#2eb37a", fg="#06281b"),
        "ghost": dict(bg=None, hover=PAL["card2"], fg=PAL["muted"]),
    }

    def __init__(self, parent, text, command=None, kind="secondary", big=False):
        st = self.STYLES[kind]
        bg = st["bg"] or parent.cget("bg")
        super().__init__(
            parent, text=text, bg=bg, fg=st["fg"], font=(FONT, 11 if big else 10, "bold"),
            padx=22 if big else 14, pady=11 if big else 7, cursor="hand2",
        )
        self.st, self.base_bg, self.cmd = st, bg, command
        self.enabled, self.pressed = True, False
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<ButtonRelease-1>", self._release)

    def _enter(self, _e):
        if self.enabled:
            self.configure(bg=self.st["hover"])

    def _leave(self, _e):
        self.configure(bg=self.base_bg if self.enabled else PAL["disabled"])

    def _press(self, _e):
        self.pressed = True

    def _release(self, e):
        inside = 0 <= e.x <= self.winfo_width() and 0 <= e.y <= self.winfo_height()
        if self.pressed and self.enabled and inside and self.cmd:
            self.cmd()
        self.pressed = False

    def set_enabled(self, enabled: bool):
        self.enabled = enabled
        self.configure(
            bg=self.base_bg if enabled else PAL["disabled"],
            fg=self.st["fg"] if enabled else PAL["disabled_text"],
            cursor="hand2" if enabled else "arrow",
        )


class ScrollFrame(tk.Frame):
    """A frame whose content scrolls with the mouse wheel."""

    def __init__(self, parent, bg):
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview, style="Dark.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.vsb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self.win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.win, width=e.width))


def wrap(label: tk.Label):
    """Makes a label re-wrap its text to the width it is given."""
    label.bind("<Configure>", lambda e: label.configure(wraplength=max(120, e.width - 6)))
    return label


def card(parent, pad=16, bg=None, border=True):
    f = tk.Frame(parent, bg=bg or PAL["card"], highlightthickness=1 if border else 0,
                 highlightbackground=PAL["line"], bd=0)
    inner = tk.Frame(f, bg=bg or PAL["card"])
    inner.pack(fill="both", expand=True, padx=pad, pady=pad)
    return f, inner


def chip(parent, text, bg=None, fg=None):
    return tk.Label(parent, text=text, bg=bg or PAL["accent_dark"], fg=fg or PAL["text"],
                    font=(FONT, 9, "bold"), padx=9, pady=3)


# --------------------------------------------------------------------------- app
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.a1 = None
        self.a2 = None
        self.busy = False
        self.client = None
        self.snapshot = None
        self.past: list = []
        self.ideas: list = []
        self.package = None
        self.project_dir = None
        self.buttons: list = []
        self.idea_buttons: list = []
        self.prompt_btns: list = []
        self.page = 1
        self.pages: dict = {}
        self.scrolls: dict = {}
        self.nav: dict = {}
        self.log_visible = False

        self.build_ui()
        self.show_page(1)
        self.pump()
        self.start_task("Loading tools", self._load_modules, self._after_load)

    # ------------------------------------------------------------------ layout
    def build_ui(self):
        root = self.root
        root.title("Shorts Studio")
        root.geometry("1120x780")
        root.minsize(960, 640)
        root.configure(bg=PAL["bg"])

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Dark.Vertical.TScrollbar", troughcolor=PAL["bg"], background=PAL["line"],
                        bordercolor=PAL["bg"], arrowcolor=PAL["muted"], lightcolor=PAL["line"], darkcolor=PAL["line"])
        style.map("Dark.Vertical.TScrollbar", background=[("active", PAL["accent"])])
        style.configure("Accent.Horizontal.TProgressbar", troughcolor=PAL["bg"], background=PAL["accent"],
                        bordercolor=PAL["bg"], lightcolor=PAL["accent"], darkcolor=PAL["accent"])

        root.columnconfigure(1, weight=1)
        root.rowconfigure(0, weight=1)

        # ---- sidebar
        side = tk.Frame(root, bg=PAL["side"], width=250)
        side.grid(row=0, column=0, sticky="ns")
        side.grid_propagate(False)
        tk.Label(side, text="Shorts Studio", bg=PAL["side"], fg=PAL["text"], font=(FONT, 17, "bold"),
                 anchor="w").pack(fill="x", padx=22, pady=(26, 0))
        tk.Label(side, text="History POV Shorts", bg=PAL["side"], fg=PAL["muted"], font=(FONT, 10),
                 anchor="w").pack(fill="x", padx=22, pady=(0, 24))
        for n, title, sub in [(1, "Choose a story", "Pick the idea"), (2, "Make the clips", "Use Gemini"), (3, "Make and post", "Edit and upload")]:
            self.nav[n] = self.make_nav_item(side, n, title, sub)

        tk.Frame(side, bg=PAL["side"]).pack(fill="both", expand=True)
        self.last_line = tk.Label(side, text="", bg=PAL["side"], fg=PAL["muted"], font=(FONT, 9), anchor="w",
                                  justify="left", wraplength=210)
        self.last_line.pack(fill="x", padx=22, pady=(0, 6))
        self.btn_log = FlatButton(side, "Show details", self.toggle_log, kind="ghost")
        self.btn_log.pack(fill="x", padx=14, pady=(0, 16))

        # ---- main area
        main = tk.Frame(root, bg=PAL["bg"])
        main.grid(row=0, column=1, sticky="nsew")
        main.columnconfigure(0, weight=1)
        main.rowconfigure(2, weight=1)

        top = tk.Frame(main, bg=PAL["bg"])
        top.grid(row=0, column=0, sticky="ew", padx=30, pady=(22, 6))
        top.columnconfigure(0, weight=1)
        self.title = tk.Label(top, text="", bg=PAL["bg"], fg=PAL["text"], font=(FONT, 20, "bold"), anchor="w")
        self.title.grid(row=0, column=0, sticky="w")
        self.subtitle = tk.Label(top, text="", bg=PAL["bg"], fg=PAL["muted"], font=(FONT, 10), anchor="w")
        self.subtitle.grid(row=1, column=0, sticky="w")
        self.status = tk.Label(top, text="Starting...", bg=PAL["bg"], fg=PAL["accent"], font=(FONT, 10, "bold"), anchor="e")
        self.status.grid(row=0, column=1, rowspan=2, sticky="e")

        self.progress = ttk.Progressbar(main, mode="indeterminate", style="Accent.Horizontal.TProgressbar")
        self.progress.grid(row=1, column=0, sticky="ew", padx=30, pady=(0, 6))
        self.progress.grid_remove()

        self.content = tk.Frame(main, bg=PAL["bg"])
        self.content.grid(row=2, column=0, sticky="nsew")
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(0, weight=1)

        self.log_frame = tk.Frame(main, bg=PAL["side"])
        self.log = tk.Text(self.log_frame, height=11, wrap="word", font=("Consolas", 9), state="disabled",
                           bg="#070a12", fg="#c9d3ee", relief="flat", bd=0, padx=10, pady=8)
        lsb = ttk.Scrollbar(self.log_frame, orient="vertical", command=self.log.yview, style="Dark.Vertical.TScrollbar")
        self.log.configure(yscrollcommand=lsb.set)
        lsb.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)

        for n in (1, 2, 3):
            sf = ScrollFrame(self.content, PAL["bg"])
            sf.grid(row=0, column=0, sticky="nsew")
            self.scrolls[n] = sf
            self.pages[n] = sf
        self.build_page1(self.scrolls[1].inner)
        self.build_page2(self.scrolls[2].inner)
        self.build_page3(self.scrolls[3].inner)

        root.bind_all("<MouseWheel>", self.on_wheel)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    def make_nav_item(self, parent, n, title, sub):
        row = tk.Frame(parent, bg=PAL["side"], cursor="hand2")
        row.pack(fill="x", padx=12, pady=3)
        badge = tk.Label(row, text=str(n), bg=PAL["card2"], fg=PAL["text"], font=(FONT, 11, "bold"), width=3, pady=6)
        badge.pack(side="left", padx=(8, 10), pady=8)
        box = tk.Frame(row, bg=PAL["side"])
        box.pack(side="left", fill="x", expand=True)
        t = tk.Label(box, text=title, bg=PAL["side"], fg=PAL["text"], font=(FONT, 11, "bold"), anchor="w")
        t.pack(fill="x")
        s = tk.Label(box, text=sub, bg=PAL["side"], fg=PAL["muted"], font=(FONT, 9), anchor="w")
        s.pack(fill="x")
        for w in (row, badge, box, t, s):
            w.bind("<Button-1>", lambda e, n=n: self.show_page(n))
        return dict(row=row, badge=badge, box=box, title=t, sub=s)

    def refresh_nav(self):
        done = {1: self.project_dir is not None, 2: False, 3: False}
        if self.project_dir and self.package:
            need = len(self.package["script_beats"])
            done[2] = len(list_clips(self.project_dir)) >= need
            done[3] = (self.project_dir / "final_short.mp4").exists()
        for n, item in self.nav.items():
            active = n == self.page
            bg = PAL["card"] if active else PAL["side"]
            for key in ("row", "box", "title", "sub"):
                item[key].configure(bg=bg)
            if done[n]:
                item["badge"].configure(text="\u2713", bg=PAL["ok"], fg="#06281b")
            else:
                item["badge"].configure(text=str(n), bg=PAL["accent"] if active else PAL["card2"], fg="#ffffff")

    def show_page(self, n: int):
        self.page = n
        self.pages[n].tkraise()
        titles = {
            1: ("Choose a story", "I read your channel numbers and suggest 3 ideas. You pick one."),
            2: ("Make the clips", "Copy each prompt into Gemini, download the 4 clips, then bring them here."),
            3: ("Make and post", "I edit the video, add voice and subtitles, and upload it."),
        }
        self.title.configure(text=titles[n][0])
        self.subtitle.configure(text=titles[n][1])
        self.refresh_nav()

    def toggle_log(self, force=None):
        show = (not self.log_visible) if force is None else force
        self.log_visible = show
        if show:
            self.log_frame.grid(row=3, column=0, sticky="ew", padx=0, pady=0)
            self.btn_log.configure(text="Hide details")
        else:
            self.log_frame.grid_remove()
            self.btn_log.configure(text="Show details")

    def on_wheel(self, e):
        if str(e.widget).startswith(str(self.log)):
            return
        sf = self.scrolls.get(self.page)
        if sf:
            sf.canvas.yview_scroll(int(-e.delta / 120), "units")

    def on_close(self):
        if self.busy and not messagebox.askyesno("Still working", "A job is still running. Close anyway?"):
            return
        self.root.destroy()
        os._exit(0)

    # ------------------------------------------------------------------ page 1
    def build_page1(self, p):
        pad = dict(padx=30)
        self.banner = tk.Label(p, text="", bg=PAL["warn"], fg="#2b1d00", font=(FONT, 10, "bold"), anchor="w",
                               justify="left", padx=14, pady=10)
        wrap(self.banner)

        self.resume_holder = tk.Frame(p, bg=PAL["bg"])
        self.resume_holder.pack(fill="x", **pad, pady=(4, 6))

        row = tk.Frame(p, bg=PAL["bg"])
        row.pack(fill="x", **pad, pady=(4, 10))
        self.btn_ideas = FlatButton(row, "Find story ideas", self.find_ideas, kind="primary", big=True)
        self.btn_ideas.pack(side="left")
        self.btn_more = FlatButton(row, "Show new ideas", self.find_ideas, kind="secondary")
        self.btn_more.pack(side="left", padx=10)
        self.buttons += [self.btn_ideas, self.btn_more]

        self.ideas_frame = tk.Frame(p, bg=PAL["bg"])
        self.ideas_frame.pack(fill="x", **pad)
        self.show_ideas_empty()

        c, inner = card(p, pad=14)
        c.pack(fill="x", **pad, pady=(14, 28))
        tk.Label(inner, text="Or write your own idea", bg=PAL["card"], fg=PAL["text"], font=(FONT, 11, "bold"),
                 anchor="w").pack(fill="x")
        tk.Label(inner, text="Example: You are a Roman soldier at the siege of Masada.", bg=PAL["card"],
                 fg=PAL["muted"], font=(FONT, 9), anchor="w").pack(fill="x", pady=(0, 8))
        er = tk.Frame(inner, bg=PAL["card"])
        er.pack(fill="x")
        self.own_var = tk.StringVar()
        tk.Entry(er, textvariable=self.own_var, bg=PAL["card2"], fg=PAL["text"], insertbackground=PAL["text"],
                 relief="flat", bd=0, font=(FONT, 11), highlightthickness=1, highlightbackground=PAL["line"],
                 highlightcolor=PAL["accent"]).pack(side="left", fill="x", expand=True, ipady=8, padx=(0, 10))
        self.btn_own = FlatButton(er, "Use my idea", self.use_own_idea, kind="secondary")
        self.btn_own.pack(side="left")
        self.buttons.append(self.btn_own)

    def show_ideas_empty(self):
        for w in self.ideas_frame.winfo_children():
            w.destroy()
        c, inner = card(self.ideas_frame, pad=18)
        c.pack(fill="x")
        tk.Label(inner, text="No ideas yet", bg=PAL["card"], fg=PAL["text"], font=(FONT, 12, "bold"), anchor="w").pack(fill="x")
        wrap(tk.Label(inner, text="Click 'Find story ideas'. The first time, a browser may ask you to sign in to YouTube.",
                      bg=PAL["card"], fg=PAL["muted"], font=(FONT, 10), anchor="w", justify="left")).pack(fill="x", pady=(4, 0))

    def show_ideas(self, ideas):
        self.ideas = ideas
        for w in self.ideas_frame.winfo_children():
            w.destroy()
        self.idea_buttons = []
        for i, idea in enumerate(ideas, 1):
            c, inner = card(self.ideas_frame, pad=16)
            c.pack(fill="x", pady=7)
            chips = tk.Frame(inner, bg=PAL["card"])
            chips.pack(fill="x")
            chip(chips, f"IDEA {i}", bg=PAL["accent"], fg="#ffffff").pack(side="left")
            if idea.get("story_type"):
                chip(chips, str(idea["story_type"]).upper()).pack(side="left", padx=6)
            if idea.get("era"):
                chip(chips, str(idea["era"]), bg=PAL["card2"], fg=PAL["muted"]).pack(side="left")

            tk.Label(inner, text=f"{idea.get('role', '?')}", bg=PAL["card"], fg=PAL["text"],
                     font=(FONT, 13, "bold"), anchor="w", justify="left").pack(fill="x", pady=(10, 0))
            tk.Label(inner, text=str(idea.get("location", "")), bg=PAL["card"], fg=PAL["muted"],
                     font=(FONT, 10), anchor="w").pack(fill="x")
            wrap(tk.Label(inner, text="\u201c" + str(idea.get("first_line", idea.get("hook", ""))) + "\u201d",
                          bg=PAL["card"], fg=PAL["warn"], font=(FONT, 12, "italic"), anchor="w",
                          justify="left")).pack(fill="x", pady=(8, 6))
            choice = " or ".join(str(c) for c in (idea.get("choice") or [])) or "?"
            for label, value in (("First shot", idea.get("key_object", "?")), ("Ending choice", choice), ("Why it should work", idea.get("why_it_works", ""))):
                r = tk.Frame(inner, bg=PAL["card"])
                r.pack(fill="x", pady=1)
                tk.Label(r, text=label, bg=PAL["card"], fg=PAL["muted"], font=(FONT, 9, "bold"), width=17, anchor="nw").pack(side="left")
                wrap(tk.Label(r, text=str(value), bg=PAL["card"], fg=PAL["text"], font=(FONT, 10), anchor="w",
                              justify="left")).pack(side="left", fill="x", expand=True)
            b = FlatButton(inner, "Use this idea  \u2192", lambda idea=idea: self.write_script(idea), kind="primary")
            b.pack(anchor="e", pady=(12, 0))
            self.idea_buttons.append(b)

    def show_resume_card(self):
        for w in self.resume_holder.winfo_children():
            w.destroy()
        if not self.project_dir or not self.package:
            return
        c, inner = card(self.resume_holder, pad=12, bg=PAL["card2"])
        c.pack(fill="x")
        left = tk.Frame(inner, bg=PAL["card2"])
        left.pack(side="left", fill="x", expand=True)
        tk.Label(left, text=f"Latest project: {self.project_dir.name}", bg=PAL["card2"], fg=PAL["text"],
                 font=(FONT, 10, "bold"), anchor="w").pack(fill="x")
        tk.Label(left, text=self.package["youtube_metadata"].get("title", ""), bg=PAL["card2"], fg=PAL["muted"],
                 font=(FONT, 10), anchor="w").pack(fill="x")
        FlatButton(inner, "Continue this project  \u2192", lambda: self.show_page(2), kind="secondary").pack(side="right")

    def find_ideas(self):
        def task():
            a1 = self.a1
            if self.client is None:
                self.client = self._make_client()
            if self.snapshot is None:
                print("Logging in to YouTube...")
                youtube, yt_analytics = a1.get_youtube_clients()
                print("Reading your channel analytics...")
                self.snapshot = a1.fetch_channel_snapshot(youtube, yt_analytics)
            self.past = a1.get_past_topics()
            print(f"Found {len(self.past)} earlier Short(s) to avoid repeating.")
            return a1.suggest_ideas(self.client, self.snapshot, self.past)

        self.start_task("Finding story ideas", task, self.show_ideas)

    def _make_client(self):
        if hasattr(self.a1, "make_client"):
            return self.a1.make_client()
        # older agent1 file: build the client here
        from google import genai
        from google.genai import types

        key = os.getenv("GEMINI_API_KEY")
        if not key:
            raise ValueError("GEMINI_API_KEY not found in .env file.")
        return genai.Client(api_key=key, http_options=types.HttpOptions(timeout=60000))

    def use_own_idea(self):
        text = self.own_var.get().strip()
        if not text:
            messagebox.showinfo("Your idea", "Type your idea in the box first.")
            return
        self.write_script({"custom_idea_from_creator": text})

    def write_script(self, idea):
        def task():
            a1 = self.a1
            if self.client is None:
                self.client = self._make_client()
            if self.snapshot is None:
                print("Logging in to YouTube...")
                youtube, yt_analytics = a1.get_youtube_clients()
                self.snapshot = a1.fetch_channel_snapshot(youtube, yt_analytics)
                self.past = a1.get_past_topics()
            package = a1.generate_package(self.client, self.snapshot, idea, self.past)
            project_dir = a1.get_next_project_dir()
            a1.save_project(package, project_dir)
            print(f"Created {project_dir}")
            return package, project_dir

        def done(res):
            self.set_project(res[1], res[0])
            self.show_page(2)

        self.start_task("Writing the script and prompts", task, done)

    # ------------------------------------------------------------------ page 2
    def build_page2(self, p):
        pad = dict(padx=30)
        c, inner = card(p, pad=16)
        c.pack(fill="x", **pad, pady=(4, 10))
        self.proj_label = tk.Label(inner, text="No project yet", bg=PAL["card"], fg=PAL["text"], font=(FONT, 13, "bold"), anchor="w")
        self.proj_label.pack(fill="x")
        self.info_label = wrap(tk.Label(inner, text="Choose a story in step 1 first.", bg=PAL["card"], fg=PAL["muted"],
                                        font=(FONT, 10), anchor="w", justify="left"))
        self.info_label.pack(fill="x", pady=(4, 8))
        self.script_box = tk.Text(inner, height=9, wrap="word", font=(FONT, 10), state="disabled", bg=PAL["card2"],
                                  fg=PAL["text"], relief="flat", bd=0, padx=12, pady=10)
        self.script_box.pack(fill="x")

        c2, inner2 = card(p, pad=16)
        c2.pack(fill="x", **pad, pady=10)
        head = tk.Frame(inner2, bg=PAL["card"])
        head.pack(fill="x")
        tk.Label(head, text="1. Copy each prompt into Gemini", bg=PAL["card"], fg=PAL["text"], font=(FONT, 12, "bold")).pack(side="left")
        self.btn_gemini = FlatButton(head, "Open Gemini", lambda: webbrowser.open("https://gemini.google.com"), kind="secondary")
        self.btn_gemini.pack(side="right")
        self.btn_copy_all = FlatButton(head, "Copy all 4", self.copy_all_prompts, kind="secondary")
        self.btn_copy_all.pack(side="right", padx=8)
        wrap(tk.Label(inner2, text="Use your hero reference image each time. Download the 4 clips in order: first prompt first.",
                      bg=PAL["card"], fg=PAL["muted"], font=(FONT, 10), anchor="w", justify="left")).pack(fill="x", pady=(2, 8))
        self.prompts_frame = tk.Frame(inner2, bg=PAL["card"])
        self.prompts_frame.pack(fill="x")
        self.buttons += [self.btn_gemini, self.btn_copy_all]

        c3, inner3 = card(p, pad=16)
        c3.pack(fill="x", **pad, pady=10)
        h3 = tk.Frame(inner3, bg=PAL["card"])
        h3.pack(fill="x")
        tk.Label(h3, text="2. Bring the clips here", bg=PAL["card"], fg=PAL["text"], font=(FONT, 12, "bold")).pack(side="left")
        self.clip_count = chip(h3, "0 / 4 clips", bg=PAL["card2"], fg=PAL["muted"])
        self.clip_count.pack(side="left", padx=10)
        self.btn_refresh = FlatButton(h3, "Refresh", self.refresh_clips, kind="ghost")
        self.btn_refresh.pack(side="right")
        self.btn_folder = FlatButton(h3, "Open clips folder", self.open_clips_folder, kind="secondary")
        self.btn_folder.pack(side="right", padx=8)
        self.btn_grab = FlatButton(h3, "Grab clips from Downloads", self.grab_clips, kind="primary")
        self.btn_grab.pack(side="right")
        self.buttons += [self.btn_refresh, self.btn_folder, self.btn_grab]
        self.clips_frame = tk.Frame(inner3, bg=PAL["card"])
        self.clips_frame.pack(fill="x", pady=(10, 0))

        nxt = tk.Frame(p, bg=PAL["bg"])
        nxt.pack(fill="x", **pad, pady=(6, 28))
        self.btn_next = FlatButton(nxt, "Next: make the video  \u2192", lambda: self.show_page(3), kind="primary", big=True)
        self.btn_next.pack(side="right")
        self.buttons.append(self.btn_next)

    def load_latest_project(self):
        d = latest_project_dir()
        if d is None:
            return
        try:
            pkg = json.loads((d / "package.json").read_text(encoding="utf-8"))
        except Exception as e:
            print(f"Could not read {d}: {e}")
            return
        self.set_project(d, pkg)

    def set_project(self, project_dir: Path, package: dict):
        self.project_dir, self.package = project_dir, package
        meta = package["youtube_metadata"]
        self.proj_label.configure(text=f"{project_dir.name}   -   {meta.get('title', '')}")
        choices = package.get("choice_options")
        if not choices and self.a2 is not None and hasattr(self.a2, "get_choices"):
            choices = self.a2.get_choices(package, package["script_beats"][-1]["narration"])
        first = package.get("first_line") or "(this script was made by an older version)"
        self.info_label.configure(
            text=f"First line: {first}\nHook banner: {package.get('hook_banner_text', '')}\n"
                 f"Ending choice: {' or '.join(choices) if choices else '?'}"
        )
        script = "\n\n".join(f"Beat {b['beat']}:  {b['narration']}" for b in package["script_beats"])
        self._set_text(self.script_box, script)

        for w in self.prompts_frame.winfo_children():
            w.destroy()
        for b in self.prompt_btns:  # forget the buttons of the previous project
            if b in self.buttons:
                self.buttons.remove(b)
        self.prompt_btns = []
        for i, pr in enumerate(package["video_prompts"]):
            r = tk.Frame(self.prompts_frame, bg=PAL["card2"])
            r.pack(fill="x", pady=3)
            chip(r, f"BEAT {i + 1}", bg=PAL["accent_dark"]).pack(side="left", padx=10, pady=10)
            snippet = pr.replace("\n", " ")
            snippet = snippet[:95] + "..." if len(snippet) > 95 else snippet
            tk.Label(r, text=snippet, bg=PAL["card2"], fg=PAL["muted"], font=(FONT, 9), anchor="w").pack(side="left", fill="x", expand=True)
            b = FlatButton(r, "Copy prompt", lambda i=i: self.copy_prompt(i), kind="primary")
            b.pack(side="right", padx=10, pady=6)
            self.buttons.append(b)
            self.prompt_btns.append(b)

        self.refresh_clips()
        self.show_resume_card()
        self.update_summary()

    def _set_text(self, widget: tk.Text, text: str):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    def copy_prompt(self, i: int):
        if not self.package:
            return messagebox.showinfo("No project", "Choose a story in step 1 first.")
        self.root.clipboard_clear()
        self.root.clipboard_append(self.package["video_prompts"][i])
        self.root.update()
        self.status.configure(text=f"Prompt {i + 1} copied. Paste it in Gemini.", fg=PAL["ok"])

    def copy_all_prompts(self):
        if not self.package:
            return messagebox.showinfo("No project", "Choose a story in step 1 first.")
        text = ("\n\n" + "=" * 40 + "\n\n").join(f"PROMPT {i + 1}\n\n{p}" for i, p in enumerate(self.package["video_prompts"]))
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()
        self.status.configure(text="All 4 prompts copied.", fg=PAL["ok"])

    def refresh_clips(self):
        for w in self.clips_frame.winfo_children():
            w.destroy()
        if not self.project_dir:
            return
        clips = list_clips(self.project_dir)
        need = len(self.package["script_beats"]) if self.package else 4
        ready = len(clips) >= need
        self.clip_count.configure(text=f"{min(len(clips), need)} / {need} clips",
                                  bg=PAL["ok"] if ready else PAL["card2"], fg="#06281b" if ready else PAL["muted"])
        if not clips:
            tk.Label(self.clips_frame, text="No clips yet. Download your clips, then click 'Grab clips from Downloads'.",
                     bg=PAL["card"], fg=PAL["muted"], font=(FONT, 10), anchor="w").pack(fill="x")
        else:
            used = clips[-need:] if len(clips) > need else clips
            for i, c in enumerate(clips):
                r = tk.Frame(self.clips_frame, bg=PAL["card2"])
                r.pack(fill="x", pady=2)
                if c in used:
                    chip(r, f"BEAT {used.index(c) + 1}", bg=PAL["accent_dark"]).pack(side="left", padx=10, pady=8)
                    tk.Label(r, text=c.name, bg=PAL["card2"], fg=PAL["text"], font=(FONT, 10), anchor="w").pack(side="left")
                else:
                    chip(r, "NOT USED", bg=PAL["disabled"], fg=PAL["muted"]).pack(side="left", padx=10, pady=8)
                    tk.Label(r, text=c.name, bg=PAL["card2"], fg=PAL["muted"], font=(FONT, 10), anchor="w").pack(side="left")
        self.refresh_nav()

    def grab_clips(self):
        if not self.project_dir:
            return messagebox.showinfo("No project", "Choose a story in step 1 first.")
        need = len(self.package["script_beats"])

        def task():
            self.a2.auto_collect_clips(self.project_dir / "raw_clips", expected_count=need)
            return True

        self.start_task("Grabbing clips", task, lambda _: self.refresh_clips())

    def open_clips_folder(self):
        if not self.project_dir:
            return messagebox.showinfo("No project", "Choose a story in step 1 first.")
        raw = self.project_dir / "raw_clips"
        raw.mkdir(parents=True, exist_ok=True)
        open_path(raw)

    # ------------------------------------------------------------------ page 3
    def build_page3(self, p):
        pad = dict(padx=30)
        c, inner = card(p, pad=16)
        c.pack(fill="x", **pad, pady=(4, 10))
        self.sum_title = tk.Label(inner, text="No project yet", bg=PAL["card"], fg=PAL["text"], font=(FONT, 13, "bold"), anchor="w")
        self.sum_title.pack(fill="x")
        self.sum_info = wrap(tk.Label(inner, text="", bg=PAL["card"], fg=PAL["muted"], font=(FONT, 10), anchor="w", justify="left"))
        self.sum_info.pack(fill="x", pady=(4, 0))

        c2, inner2 = card(p, pad=16)
        c2.pack(fill="x", **pad, pady=10)
        tk.Label(inner2, text="Posting options", bg=PAL["card"], fg=PAL["text"], font=(FONT, 12, "bold"), anchor="w").pack(fill="x", pady=(0, 6))
        self.var_upload = tk.BooleanVar(value=True)
        self.var_schedule = tk.BooleanVar(value=True)
        self.var_time = tk.StringVar(value="20:00")

        def check(parent, text, var):
            return tk.Checkbutton(parent, text=text, variable=var, bg=PAL["card"], fg=PAL["text"], selectcolor=PAL["card2"],
                                  activebackground=PAL["card"], activeforeground=PAL["text"], font=(FONT, 10),
                                  anchor="w", highlightthickness=0, bd=0)

        check(inner2, "Upload to YouTube when the video is ready (it is uploaded as private)", self.var_upload).pack(fill="x")
        row = tk.Frame(inner2, bg=PAL["card"])
        row.pack(fill="x", pady=(6, 0))
        check(row, "Make it public automatically at", self.var_schedule).pack(side="left")
        tk.Entry(row, textvariable=self.var_time, width=7, bg=PAL["card2"], fg=PAL["text"], insertbackground=PAL["text"],
                 relief="flat", bd=0, font=(FONT, 11), justify="center", highlightthickness=1,
                 highlightbackground=PAL["line"], highlightcolor=PAL["accent"]).pack(side="left", padx=8, ipady=4)
        tk.Label(row, text="IST  (24-hour, for example 20:00)", bg=PAL["card"], fg=PAL["muted"], font=(FONT, 10)).pack(side="left")
        wrap(tk.Label(inner2, text="If you turn the automatic public time off, the video stays private until you publish it in YouTube Studio.",
                      bg=PAL["card"], fg=PAL["muted"], font=(FONT, 9), anchor="w", justify="left")).pack(fill="x", pady=(8, 0))

        act = tk.Frame(p, bg=PAL["bg"])
        act.pack(fill="x", **pad, pady=(10, 6))
        self.btn_make = FlatButton(act, "Make video + upload", self.make_video, kind="success", big=True)
        self.btn_make.pack(side="left")
        wrap(tk.Label(p, text="This takes a few minutes. You can click 'Show details' on the left to watch what it is doing.",
                      bg=PAL["bg"], fg=PAL["muted"], font=(FONT, 9), anchor="w", justify="left")).pack(fill="x", **pad)

        more = tk.Frame(p, bg=PAL["bg"])
        more.pack(fill="x", **pad, pady=(14, 28))
        self.btn_final = FlatButton(more, "Open final video", self.open_final, kind="secondary")
        self.btn_final.pack(side="left")
        self.btn_proj = FlatButton(more, "Open project folder", self.open_project, kind="secondary")
        self.btn_proj.pack(side="left", padx=8)
        self.btn_reupload = FlatButton(more, "Upload again (no re-edit)", self.upload_again, kind="secondary")
        self.btn_reupload.pack(side="left")
        self.buttons += [self.btn_make, self.btn_final, self.btn_proj, self.btn_reupload]

    def update_summary(self):
        if not self.project_dir or not self.package:
            return
        meta = self.package["youtube_metadata"]
        self.sum_title.configure(text=f"{self.project_dir.name}   -   {meta.get('title', '')}")
        need = len(self.package["script_beats"])
        have = len(list_clips(self.project_dir))
        final = "yes" if (self.project_dir / "final_short.mp4").exists() else "not yet"
        self.sum_info.configure(text=f"Clips ready: {have} / {need}\nFinal video made: {final}")

    def apply_settings(self) -> bool:
        a2 = self.a2
        t = self.var_time.get().strip()
        m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", t)
        if not m:
            messagebox.showinfo("Time", "Write the time like 20:00 (24-hour).")
            return False
        a2.AUTO_UPLOAD = self.var_upload.get()
        a2.SCHEDULE_PUBLISH = self.var_schedule.get()
        a2.POST_TIME_IST = f"{int(m.group(1)):02d}:{m.group(2)}"
        return True

    def make_video(self):
        if not self.project_dir:
            return messagebox.showinfo("No project", "Choose a story in step 1 first.")
        if not self.apply_settings():
            return
        need = len(self.package["script_beats"])
        clips = list_clips(self.project_dir)
        if not clips:
            if not messagebox.askyesno("No clips yet", f"There are no clips in this project.\nTake the {need} newest videos from your Downloads folder?"):
                return
        elif len(clips) < need:
            return messagebox.showinfo("Clips missing", f"Need {need} clips, found {len(clips)}.")
        self.start_task("Making the video (a few minutes)", self.a2.main, self.on_video_done)

    def on_video_done(self, _):
        self.refresh_clips()
        self.update_summary()
        if self.var_upload.get():
            messagebox.showinfo("Finished", "The video is made and the upload step has finished.\nOpen 'Show details' for the Studio link.")
        else:
            messagebox.showinfo("Finished", "The video is ready. Click 'Open final video' to watch it.")

    def open_final(self):
        if not self.project_dir:
            return
        f = self.project_dir / "final_short.mp4"
        if f.exists():
            open_path(f)
        else:
            messagebox.showinfo("Not ready", "final_short.mp4 does not exist yet.")

    def open_project(self):
        if self.project_dir:
            open_path(self.project_dir)

    def upload_again(self):
        if not self.project_dir:
            return
        f = self.project_dir / "final_short.mp4"
        if not f.exists():
            return messagebox.showinfo("Not ready", "There is no final_short.mp4 to upload yet.")
        if not self.apply_settings():
            return
        meta = self.package["youtube_metadata"]
        self.start_task("Uploading", lambda: self.a2.try_upload(f, meta), None)

    # ------------------------------------------------------------ background work
    def set_busy(self, busy: bool, label: str = ""):
        self.busy = busy
        for b in self.buttons + self.idea_buttons:
            try:
                b.set_enabled(not busy)
            except tk.TclError:
                pass
        if busy:
            self.status.configure(text=f"{label}...", fg=PAL["accent"])
            self.progress.grid()
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.grid_remove()
            self.status.configure(text="Ready", fg=PAL["ok"])

    def start_task(self, label, fn, on_done=None):
        if self.busy:
            return
        self.set_busy(True, label)

        def worker():
            try:
                result = fn()
                EVENTS.put(("done", on_done, result, None))
            except Exception:
                EVENTS.put(("done", on_done, None, traceback.format_exc()))

        threading.Thread(target=worker, daemon=True).start()

    def pump(self):
        try:
            while True:
                ev = EVENTS.get_nowait()
                if ev[0] == "log":
                    self.append_log(ev[1])
                elif ev[0] == "done":
                    _, on_done, result, err = ev
                    self.set_busy(False)
                    if err:
                        self.append_log("\nERROR:\n" + err + "\n")
                        self.toggle_log(True)
                        self.status.configure(text="Something went wrong", fg=PAL["bad"])
                        messagebox.showerror("Something went wrong", friendly_error(err) + "\n\n(The details are in the box at the bottom and in app_log.txt.)")
                    elif on_done:
                        on_done(result)
                    self.refresh_nav()
        except queue.Empty:
            pass
        self.root.after(100, self.pump)

    def append_log(self, text: str):
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(text)
        except OSError:
            pass
        t = self.log
        t.configure(state="normal")
        parts = text.replace("\r\n", "\n").split("\r")
        for i, seg in enumerate(parts):
            if i > 0:  # carriage return = progress-bar update: rewrite the last line
                t.delete("end-1c linestart", "end-1c")
            t.insert("end", seg)
        t.see("end")
        t.configure(state="disabled")
        lines = [ln.strip() for ln in text.replace("\r", "\n").splitlines() if ln.strip()]
        if lines:
            self.last_line.configure(text=lines[-1][:80])

    # ------------------------------------------------------------------ startup
    def _load_modules(self):
        import agent1_strategist as a1
        import agent2_publisher as a2

        a2.CONFIRM_CLIP_ORDER = False  # the window shows the clip order instead of asking
        self.a1, self.a2 = a1, a2
        print("Tools loaded.")
        return True

    def _after_load(self, _):
        old = []
        if not hasattr(self.a1, "check_package"):
            old.append("agent1_strategist.py")
        if not hasattr(self.a2, "next_publish_time") or not hasattr(self.a2, "find_cta_start"):
            old.append("agent2_publisher.py")
        if old:
            self.banner.configure(text="Old version found: " + " and ".join(old) +
                                       ". Copy the newest file(s) into this folder, then restart the app to get the new opening rules, the ending card and scheduled posting.")
            self.banner.pack(fill="x", padx=30, pady=(4, 8), before=self.resume_holder)
        self.load_latest_project()
        self.status.configure(text="Ready", fg=PAL["ok"])


def main():
    sys.stdout = sys.stderr = QueueWriter()
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharper text on Windows
    except Exception:
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        (APP_DIR / "app_crash.txt").write_text(traceback.format_exc(), encoding="utf-8")
        raise