"""
Song Grabber (GUI) - desktop app around yt-dlp.
Search by song name OR paste a video / playlist URL -> preview -> download as MP3 (audio) or MP4 (video),
with cover + metadata. Search results keep loading as you scroll (like YouTube).

Needs: python -m pip install -U yt-dlp customtkinter pillow   (+ ffmpeg for MP3/MP4/cover/preview)
"""
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from tkinter import filedialog, messagebox

import customtkinter as ctk
import yt_dlp
from PIL import Image

DEFAULT_DIR = r"C:\Users\LT-17\Downloads\Favorite Songs"
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".song_grabber.json")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SQUARE_CROP = "crop='if(gt(ih,iw),iw,ih)':'if(gt(iw,ih),ih,iw)'"  # square album art for MP3
PAGE = 20            # results added per "page"
MAX_RESULTS = 1000   # safety cap for one search

MP3_QUALITIES = ["128 kbps", "192 kbps", "320 kbps"]
MP4_QUALITIES = ["Best", "1080p", "720p", "480p", "360p"]


# ------------------------------------------------------------------ helpers
def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
    except Exception:
        pass


def safe_name(s):
    return re.sub(r'[<>:"/\\|?*]+', "_", s or "").strip(" .")[:80] or "Playlist"


def shorten(s, n):
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


def fmt_dur(sec):
    if not sec:
        return ""
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def norm(e):
    vid = e.get("id")
    url = e.get("url") or e.get("webpage_url") or ""
    if not url.startswith("http"):
        url = f"https://www.youtube.com/watch?v={vid}"
    return {
        "id": vid,
        "url": url,
        "title": e.get("title") or "Unknown",
        "channel": e.get("channel") or e.get("uploader") or "",
        "duration": e.get("duration"),
        "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
    }


# ------------------------------------------------------------------ spotify (via spotDL)
# Spotify audio is DRM protected. spotDL reads track info from Spotify, finds the song on YouTube Music /
# YouTube, downloads it and writes cover art + tags. We use `spotdl save` to LIST tracks and
# `spotdl download` to fetch them.
SPOTIFY_RE = re.compile(r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?|spotify:)(track|album|playlist)[/:]([A-Za-z0-9]{10,30})")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def parse_spotify_url(text):
    m = SPOTIFY_RE.search(text or "")
    return (m.group(1), m.group(2)) if m else None


def spotdl_cmd(*args):
    return [sys.executable, "-m", "spotdl", *args]


def spotdl_extra(cfg):
    """Optional own Spotify app keys (put spotify_client_id / spotify_client_secret in the config json)."""
    if cfg.get("spotify_client_id") and cfg.get("spotify_client_secret"):
        return ["--client-id", cfg["spotify_client_id"], "--client-secret", cfg["spotify_client_secret"]]
    return []


def last_line(text, default):
    lines = [l.strip() for l in ANSI_RE.sub("", text or "").splitlines() if l.strip()]
    return lines[-1][:200] if lines else default


def spotdl_list(kind, sid, cfg):
    url = f"https://open.spotify.com/{kind}/{sid}"
    with tempfile.TemporaryDirectory() as tmp:
        f = os.path.join(tmp, "list.spotdl")
        p = subprocess.run(
            spotdl_cmd("save", url, "--save-file", f, *spotdl_extra(cfg)),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=240, creationflags=NO_WINDOW,
        )
        if not os.path.exists(f):
            raise RuntimeError(last_line((p.stdout or "") + (p.stderr or ""), "spotDL se list nahi mili (spotdl install hai?)"))
        with open(f, encoding="utf-8") as fh:
            songs = json.load(fh)
    if not songs:
        raise RuntimeError("Is link me koi track nahi mila (private playlist?)")
    items = []
    for i, s in enumerate(songs):
        artists = s.get("artists") or ([s["artist"]] if s.get("artist") else [])
        name = s.get("name") or "Unknown"
        items.append({
            "id": f"sp:{s.get('song_id') or i}",
            "url": None,  # YouTube match is only needed for preview, resolved lazily
            "spotify_url": s.get("url") or url,
            "title": name,
            "channel": ", ".join(artists),
            "duration": s.get("duration"),
            "thumb": s.get("cover_url"),
            "meta": {"title": name, "artist_main": artists[0] if artists else ""},
        })
    if kind == "track":
        title, res_kind = items[0]["title"], "single"
    else:
        first = songs[0]
        title = first.get("list_name") or first.get("album_name") or "Spotify"
        res_kind = "playlist"
    return {"kind": res_kind, "title": title, "items": items,
            "note": f"Spotify se {len(items)} tracks mile. Download spotDL se hoga (hamesha MP3, cover + tags ke saath)."}


def spotify_result(kind, sid, cfg):
    return spotdl_list(kind, sid, cfg)


def resolve_youtube(item):
    """YouTube match used for audio PREVIEW of a Spotify item (closest duration wins). Cached on the item."""
    if item.get("url"):
        return item["url"]
    m = item["meta"]
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch5:{m['artist_main']} {m['title']}", download=False)
    cands = [norm(e) for e in info.get("entries", []) if e and e.get("id")]
    if not cands:
        raise RuntimeError("YouTube pe match nahi mila")
    pick = cands[0]
    target = item.get("duration")
    if target:
        far = 10 ** 6
        best = min(cands, key=lambda c: abs((c.get("duration") or far) - target))
        if abs((best.get("duration") or far) - target) <= 10:
            pick = best
    item["url"] = pick["url"]
    return item["url"]


def build_opts(fmt, quality, target, hook):
    """yt-dlp options for MP3 (audio + square cover) or MP4 (video + cover), both with metadata."""
    opts = {
        "outtmpl": os.path.join(target, "%(title)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "writethumbnail": True,
        "progress_hooks": [hook],
    }
    if fmt == "MP3":
        kbps = re.sub(r"\D", "", quality) or "192"
        opts.update({
            "format": "bestaudio/best",
            "postprocessors": [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": kbps},
                {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
                {"key": "FFmpegMetadata", "add_metadata": True},
                {"key": "EmbedThumbnail"},
            ],
            "postprocessor_args": {"thumbnailsconvertor+ffmpeg_o": ["-vf", SQUARE_CROP]},
        })
    else:
        h = re.sub(r"\D", "", quality)
        cap = f"[height<=?{h}]" if h else ""
        opts.update({
            "format": f"bv*{cap}[ext=mp4]+ba[ext=m4a]/b{cap}[ext=mp4]/bv*{cap}+ba/b{cap}",
            "merge_output_format": "mp4",
            "postprocessors": [
                {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
                {"key": "FFmpegMetadata", "add_metadata": True},
                {"key": "EmbedThumbnail"},
            ],
        })
    return opts


# ---------------------------------------------------------------------- app
class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.title("🎧 Song Grabber")
        self.geometry("1020x780")
        self.minsize(880, 640)

        self.cfg = load_config()
        self.save_dir = self.cfg.get("save_dir") or DEFAULT_DIR

        self.q = queue.Queue()
        self.dl_pool = ThreadPoolExecutor(max_workers=2)
        self.thumb_pool = ThreadPoolExecutor(max_workers=4)

        self.result = {"kind": "", "title": "", "items": []}
        self.seen = set()
        self.rows = []
        self.search_text = ""
        self.search_gen = 0
        self.loading_more = False
        self.exhausted = False

        self.preview_proc = None
        self.preview_idx = None
        self.preview_token = 0
        self.has_ffmpeg = shutil.which("ffmpeg") is not None
        self.has_ffplay = shutil.which("ffplay") is not None

        self._build()
        self.after(80, self._pump)
        self.after(600, self._scroll_check)
        self.protocol("WM_DELETE_WINDOW", self._close)

    # ---------------------------------------------------------------- UI
    def _build(self):
        pad = {"padx": 14}

        ctk.CTkLabel(self, text="🎧 Song Grabber", font=ctk.CTkFont(size=24, weight="bold")).pack(
            anchor="w", pady=(12, 0), **pad)
        ctk.CTkLabel(self, text="Song ka naam likho ya YouTube video / playlist ka link paste karo",
                     text_color="gray65").pack(anchor="w", **pad)

        if not self.has_ffmpeg:
            ctk.CTkLabel(
                self,
                text="⚠ ffmpeg nahi mila. Command Prompt me chalao:  winget install Gyan.FFmpeg  "
                     "phir app dubara kholo (bina ffmpeg ke MP3/MP4 + cover nahi banega).",
                text_color="#ffb070", wraplength=960, justify="left",
            ).pack(anchor="w", pady=(6, 0), **pad)

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", pady=(10, 4), **pad)
        self.entry = ctk.CTkEntry(bar, height=40,
                                  placeholder_text="Song ka naam  |  YouTube link / playlist  |  Spotify track / album / playlist link")
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", lambda e: self.search())
        self.search_btn = ctk.CTkButton(bar, text="Search", width=110, height=40, command=self.search)
        self.search_btn.pack(side="left", padx=(8, 0))

        # format / quality
        opts = ctk.CTkFrame(self, fg_color="transparent")
        opts.pack(fill="x", pady=(2, 4), **pad)
        ctk.CTkLabel(opts, text="Format:").pack(side="left")
        self.fmt = ctk.CTkSegmentedButton(opts, values=["MP3", "MP4"], width=120, command=self._fmt_changed)
        self.fmt.set(self.cfg.get("fmt", "MP3"))
        self.fmt.pack(side="left", padx=(6, 14))
        ctk.CTkLabel(opts, text="Quality:").pack(side="left")
        self.quality = ctk.CTkOptionMenu(opts, values=MP3_QUALITIES, width=110)
        self.quality.pack(side="left", padx=(6, 14))
        self.sub_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(opts, text="Playlist ke liye alag folder", variable=self.sub_var).pack(side="left")
        self.status = ctk.CTkLabel(opts, text="", text_color="gray70")
        self.status.pack(side="right")
        self._fmt_changed(self.fmt.get(), keep=self.cfg.get("quality"))

        # save location
        loc = ctk.CTkFrame(self, fg_color="transparent")
        loc.pack(fill="x", pady=(0, 6), **pad)
        ctk.CTkLabel(loc, text="Save to:").pack(side="left")
        self.loc_label = ctk.CTkLabel(loc, text=self.save_dir, text_color="gray80", anchor="w")
        self.loc_label.pack(side="left", fill="x", expand=True, padx=8)
        ctk.CTkButton(loc, text="📁 Open", width=70, fg_color="gray25", hover_color="gray35",
                      command=self.open_folder).pack(side="right")
        ctk.CTkButton(loc, text="Browse...", width=90, command=self.browse_folder).pack(side="right", padx=6)

        head = ctk.CTkFrame(self, fg_color="transparent")
        head.pack(fill="x", **pad)
        self.res_title = ctk.CTkLabel(head, text="Results", font=ctk.CTkFont(weight="bold"))
        self.res_title.pack(side="left")
        ctk.CTkButton(head, text="Download selected", width=140, command=self.download_selected).pack(side="right")
        ctk.CTkButton(head, text="None", width=60, fg_color="gray25", hover_color="gray35",
                      command=lambda: self.select_all(False)).pack(side="right", padx=6)
        ctk.CTkButton(head, text="Select all", width=80, fg_color="gray25", hover_color="gray35",
                      command=lambda: self.select_all(True)).pack(side="right")
        self.more_btn = ctk.CTkButton(head, text="Load more", width=90, fg_color="gray25", hover_color="gray35",
                                      command=self.load_more)
        self.more_btn.pack(side="right", padx=6)

        self.results = ctk.CTkScrollableFrame(self)
        self.results.pack(fill="both", expand=True, pady=(6, 6), **pad)

        ctk.CTkLabel(self, text="Downloads", font=ctk.CTkFont(weight="bold")).pack(anchor="w", **pad)
        self.dl_frame = ctk.CTkScrollableFrame(self, height=160)
        self.dl_frame.pack(fill="x", pady=(4, 12), **pad)

    def set_status(self, text, color="gray70"):
        self.status.configure(text=text, text_color=color)

    def _pump(self):
        """Run UI updates queued by worker threads (tkinter is not thread-safe)."""
        try:
            while True:
                fn = self.q.get_nowait()
                try:
                    fn()
                except Exception:
                    pass
        except queue.Empty:
            pass
        self.after(80, self._pump)

    def _fmt_changed(self, value, keep=None):
        vals = MP3_QUALITIES if value == "MP3" else MP4_QUALITIES
        self.quality.configure(values=vals)
        self.quality.set(keep if keep in vals else ("192 kbps" if value == "MP3" else "Best"))

    def browse_folder(self):
        path = filedialog.askdirectory(title="Download folder chuno", initialdir=self.save_dir)
        if path:
            self.save_dir = os.path.normpath(path)
            self.loc_label.configure(text=self.save_dir)
            self.cfg["save_dir"] = self.save_dir
            save_config(self.cfg)

    def open_folder(self):
        os.makedirs(self.save_dir, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(self.save_dir)
        else:
            webbrowser.open("file://" + self.save_dir)

    # ------------------------------------------------------------ search
    def search(self):
        text = self.entry.get().strip()
        if not text:
            return
        self.search_gen += 1
        gen = self.search_gen
        self.search_text = text
        self.loading_more = True
        self.exhausted = False
        self.search_btn.configure(state="disabled", text="Searching...")
        self.set_status("Dhundh raha hoon...")
        threading.Thread(target=self._search_worker, args=(text, gen, PAGE, True), daemon=True).start()

    def load_more(self):
        if (self.loading_more or self.exhausted or self.result["kind"] != "search"
                or len(self.result["items"]) >= MAX_RESULTS):
            return
        self.loading_more = True
        self.set_status("Aur results la raha hoon...")
        count = len(self.result["items"]) + PAGE
        threading.Thread(target=self._search_worker,
                         args=(self.search_text, self.search_gen, count, False), daemon=True).start()

    def _search_worker(self, text, gen, count, fresh):
        try:
            sp = parse_spotify_url(text)
            if sp:
                res = spotify_result(sp[0], sp[1], self.cfg)
                self.q.put(lambda: self._search_done(gen, res, fresh))
                return
            opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True}
            with yt_dlp.YoutubeDL(opts) as ydl:
                if re.match(r"https?://", text):
                    info = ydl.extract_info(text, download=False)
                    if info.get("entries"):
                        items = [norm(e) for e in info["entries"] if e and e.get("id")]
                        res = {"kind": "playlist", "title": info.get("title") or "Playlist", "items": items}
                    else:
                        res = {"kind": "single", "title": info.get("title") or "", "items": [norm(info)]}
                else:
                    info = ydl.extract_info(f"ytsearch{count}:{text}", download=False)
                    items = [norm(e) for e in info.get("entries", []) if e and e.get("id")]
                    res = {"kind": "search", "title": f"“{text}”", "items": items}
            self.q.put(lambda: self._search_done(gen, res, fresh))
        except Exception as ex:
            msg = str(ex)[:200]
            self.q.put(lambda: self._search_failed(gen, msg))

    def _search_failed(self, gen, msg):
        if gen != self.search_gen:
            return
        self.loading_more = False
        self.search_btn.configure(state="normal", text="Search")
        self.set_status("Error: " + msg, "#ff7b7b")

    def _search_done(self, gen, res, fresh):
        if gen != self.search_gen:
            return  # an older search finished late
        self.search_btn.configure(state="normal", text="Search")
        if fresh:
            self.stop_preview()
            for w in self.results.winfo_children():
                w.destroy()
            self.rows = []
            self.seen = set()
            self.result = {"kind": res["kind"], "title": res["title"], "items": []}
        before = len(self.result["items"])
        default_checked = res["kind"] == "playlist"
        for it in res["items"]:
            if it["id"] in self.seen:
                continue
            self.seen.add(it["id"])
            self.result["items"].append(it)
            self._add_row(len(self.result["items"]) - 1, it, default_checked)
        added = len(self.result["items"]) - before
        self.loading_more = False
        if res["kind"] == "search":
            if added == 0:
                self.exhausted = True
        else:
            self.exhausted = True
        n = len(self.result["items"])
        if n == 0:
            self.res_title.configure(text="Results")
            self.set_status("Kuch nahi mila, dusra naam try karo", "#ffb070")
            return
        self.res_title.configure(text=f"{self.result['title']}   ({n} songs)")
        self.set_status("Aur results ke liye neeche scroll karo" if not self.exhausted else res.get("note", ""))
        self.more_btn.configure(state="disabled" if self.exhausted else "normal")

    def _add_row(self, i, it, checked):
        var = ctk.BooleanVar(value=checked)
        row = ctk.CTkFrame(self.results)
        row.pack(fill="x", pady=3, padx=4)
        row.grid_columnconfigure(2, weight=1)
        ctk.CTkCheckBox(row, text="", variable=var, width=24).grid(row=0, column=0, padx=(8, 2), pady=8)
        thumb = ctk.CTkLabel(row, text="", width=96, height=54, fg_color="#000000", corner_radius=6)
        thumb.grid(row=0, column=1, padx=6, pady=6)
        info = ctk.CTkFrame(row, fg_color="transparent")
        info.grid(row=0, column=2, sticky="ew", padx=6)
        ctk.CTkLabel(info, text=shorten(it["title"], 68), anchor="w",
                     font=ctk.CTkFont(weight="bold")).pack(fill="x")
        sub = "  ·  ".join(x for x in [shorten(it["channel"], 40), fmt_dur(it["duration"])] if x)
        ctk.CTkLabel(info, text=sub, anchor="w", text_color="gray65").pack(fill="x")
        prev = ctk.CTkButton(row, text="▶ Preview", width=96, fg_color="gray25", hover_color="gray35",
                             command=lambda i=i: self.toggle_preview(i))
        prev.grid(row=0, column=3, padx=4)
        ctk.CTkButton(row, text="⬇ Download", width=100,
                      command=lambda it=it: self.download([it])).grid(row=0, column=4, padx=(4, 8))
        self.rows.append({"var": var, "item": it, "prev": prev})
        self.thumb_pool.submit(self._load_thumb, it["thumb"], thumb)

    def _scroll_check(self):
        """Infinite scroll: when the list is scrolled near the bottom (or too short to scroll), load more."""
        try:
            if self.result["kind"] == "search" and not self.loading_more and not self.exhausted and self.rows:
                top, bottom = self.results._parent_canvas.yview()
                if bottom >= 0.92:
                    self.load_more()
        except Exception:
            pass
        self.after(500, self._scroll_check)

    def _load_thumb(self, url, label):
        if not url:
            return
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read()
            img = Image.open(io.BytesIO(data)).convert("RGB").resize((96, 54))
        except Exception:
            return

        def apply():
            ci = ctk.CTkImage(light_image=img, dark_image=img, size=(96, 54))
            label.configure(image=ci)
            label.image = ci

        self.q.put(apply)

    def select_all(self, value):
        for r in self.rows:
            r["var"].set(value)

    # ----------------------------------------------------------- preview
    def toggle_preview(self, idx):
        if self.preview_idx == idx:
            self.stop_preview()
            self.set_status("")
            return
        self.stop_preview()
        item = self.result["items"][idx]
        if not self.has_ffplay:
            webbrowser.open(item.get("url") or item.get("spotify_url"))
            self.set_status("ffplay nahi mila, isliye browser me khol diya", "#ffb070")
            return
        self.preview_idx = idx
        self.rows[idx]["prev"].configure(text="■ Stop")
        self.set_status("Preview load ho raha hai...")
        token = self.preview_token
        threading.Thread(target=self._preview_worker, args=(token, item), daemon=True).start()

    def _preview_worker(self, token, item):
        try:
            url = resolve_youtube(item)
            opts = {"quiet": True, "no_warnings": True, "format": "bestaudio/best", "noplaylist": True}
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            stream = info.get("url") or info["formats"][-1]["url"]
            ua = (info.get("http_headers") or {}).get("User-Agent", "Mozilla/5.0")
            self.q.put(lambda: self._start_play(token, stream, ua))
        except Exception as ex:
            msg = str(ex)[:150]
            self.q.put(lambda: self._preview_failed(token, msg))

    def _start_play(self, token, stream, ua):
        if token != self.preview_token:
            return
        try:
            proc = subprocess.Popen(
                ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-user_agent", ua, stream],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
            )
        except Exception as ex:
            self._preview_failed(token, str(ex)[:150])
            return
        self.preview_proc = proc
        self.set_status("▶ Preview chal raha hai")

        def watch():
            proc.wait()
            self.q.put(lambda: self._preview_ended(token))

        threading.Thread(target=watch, daemon=True).start()

    def _preview_failed(self, token, msg):
        if token != self.preview_token:
            return
        self.stop_preview()
        self.set_status("Preview error: " + msg, "#ff7b7b")

    def _preview_ended(self, token):
        if token == self.preview_token:
            self.stop_preview()
            self.set_status("")

    def stop_preview(self):
        self.preview_token += 1
        p, self.preview_proc = self.preview_proc, None
        if p and p.poll() is None:
            try:
                p.kill()
            except Exception:
                pass
        self.preview_idx = None
        for r in self.rows:
            try:
                r["prev"].configure(text="▶ Preview")
            except Exception:
                pass

    # ---------------------------------------------------------- download
    def download_selected(self):
        self.download([r["item"] for r in self.rows if r["var"].get()])

    def download(self, items):
        if not items:
            self.set_status("Pehle koi song tick karo", "#ffb070")
            return
        if not self.has_ffmpeg:
            messagebox.showerror("ffmpeg chahiye",
                                 "MP3/MP4 + cover ke liye ffmpeg install karo:\n\nwinget install Gyan.FFmpeg\n\n"
                                 "phir app dubara kholo.")
            return
        fmt, quality = self.fmt.get(), self.quality.get()
        self.cfg.update({"fmt": fmt, "quality": quality})
        save_config(self.cfg)
        folder = self.result["title"].strip("“” ") if (self.result["kind"] == "playlist" and self.sub_var.get()) else ""
        for it in items:
            frame = ctk.CTkFrame(self.dl_frame)
            frame.pack(fill="x", pady=3, padx=4)
            ctk.CTkLabel(frame, text=f"[{'MP3' if it.get('spotify_url') else fmt}] " + shorten(it["title"], 76), anchor="w").pack(fill="x", padx=10, pady=(6, 0))
            status = ctk.CTkLabel(frame, text="Queue me hai...", anchor="w", text_color="gray65")
            status.pack(fill="x", padx=10)
            bar = ctk.CTkProgressBar(frame)
            bar.set(0)
            bar.pack(fill="x", padx=10, pady=(2, 8))
            self.dl_pool.submit(self._dl_worker, it, fmt, quality, self.save_dir, folder, status, bar)
        self.set_status(f"{len(items)} item queue me daale")

    def _dl_worker(self, it, fmt, quality, base, folder, status, bar):
        target = os.path.join(base, safe_name(folder)) if folder else base
        os.makedirs(target, exist_ok=True)
        stage = {"n": 0}

        def hook(d):
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                if total:
                    f = min(d["downloaded_bytes"] / total, 1.0)
                    label = "Video" if (fmt == "MP4" and stage["n"] == 0) else ("Audio" if fmt == "MP4" else "Downloading")
                    self.q.put(lambda: (bar.set(f), status.configure(text=f"{label} {int(f * 100)}%")))
            elif d["status"] == "finished":
                stage["n"] += 1
                self.q.put(lambda: (bar.set(1), status.configure(text="Processing + cover/metadata laga raha hoon...")))

        try:
            if it.get("spotify_url"):
                self._dl_spotify(it, fmt, quality, target, status, bar)
            else:
                with yt_dlp.YoutubeDL(build_opts(fmt, quality, target, hook)) as ydl:
                    ydl.extract_info(it["url"], download=True)
            self.q.put(lambda: status.configure(text="✔ Ho gaya", text_color="#5fd38a"))
        except Exception as ex:
            msg = str(ex)[:160]
            self.q.put(lambda: status.configure(text="✖ " + msg, text_color="#ff7b7b"))

    def _dl_spotify(self, it, fmt, quality, target, status, bar):
        """Download one Spotify track with spotDL (always MP3; bitrate follows the quality menu)."""
        kbps = re.sub(r"\D", "", quality) if fmt == "MP3" else ""
        bitrate = (kbps or "192") + "k"
        cmd = spotdl_cmd(
            "download", it["spotify_url"],
            # try several public sources in order, so songs missing on YouTube Music can still be found
            "--audio", "youtube-music", "youtube", "soundcloud", "bandcamp",
            "--output", os.path.join(target, "{artists} - {title}.{output-ext}"),
            "--format", "mp3", "--bitrate", bitrate, "--threads", "1",
            *spotdl_extra(self.cfg),
        )

        def busy():
            bar.configure(mode="indeterminate")
            bar.start()
            status.configure(text="spotDL se download ho raha hai (YouTube match + cover + tags)...")

        def idle():
            bar.stop()
            bar.configure(mode="determinate")
            bar.set(1)

        self.q.put(busy)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               creationflags=NO_WINDOW)
        finally:
            self.q.put(idle)
        out = ANSI_RE.sub("", (p.stdout or "") + (p.stderr or ""))
        if p.returncode != 0 or "LookupError" in out or "No results found" in out:
            raise RuntimeError("Kisi public source pe ye song nahi mila (Spotify-only track ho sakta hai). "
                               + last_line(out, ""))

    def _close(self):
        self.stop_preview()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
