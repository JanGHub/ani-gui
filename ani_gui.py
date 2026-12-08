"""ani_gui: desktop window for ani-cli. Search/trending via AniList, play/download/continue via ani-cli + mpv.
Remembers last episode + watched episodes in ani_gui_history.json.
Run: python ani_gui.py   (needs ani-cli, Git for Windows, Pillow)"""
import ctypes, io, json, os, queue, re, shutil, subprocess, tempfile, textwrap, threading, time, tkinter as tk, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import ttk
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageTk

# --- palette ---
BG, SURF, SURF2, LINE = "#0d0d12", "#16161f", "#202030", "#2c2c40"
FG, DIM, ACC, ACC2, BAD = "#f1f1f7", "#9494ab", "#8b5cf6", "#ec4899", "#ff6b81"
W, H, GAP = 170, 245, 16                      # poster size, spacing between cards
PANEL_W = 362

# --- ani-cli plumbing ---
ANI = shutil.which("ani-cli.cmd") or shutil.which("ani-cli")
# Plain "bash" on PATH is often WSL's bash.exe in System32 (fails without Hyper-V), so use Git for Windows' bash.
# `git --exec-path` is <git root>/mingw64/libexec/git-core for both the installer and scoop's portable Git (whose
# git.exe is only a shim, so the location of git.exe itself says nothing).
GIT = Path(subprocess.check_output(["git", "--exec-path"], text=True, creationflags=subprocess.CREATE_NO_WINDOW).strip()).parents[2]
BASH = str(GIT / "usr" / "bin" / "bash.exe")
ENV = {**os.environ, "PATH": f"{GIT}/mingw64/bin;{GIT}/usr/bin;" + os.environ["PATH"]}
# The scoop shim's first line is "@rem <path to the real ani-cli script>". Calling bash on it directly skips cmd.exe,
# which mangled titles containing : ' ( ) and similar.
SCRIPT = open(ANI, encoding="utf-8", errors="replace").readline().split(None, 1)[1].strip() if ANI else None
UA = "Mozilla/5.0"  # AniList/Cloudflare rejects urllib's default agent (HTTP 403, code 1010)
Q = queue.Queue()  # worker threads -> UI thread
HIST_FILE = Path(__file__).with_name("ani_gui_history.json")
MARK_FILE = Path(__file__).with_name("ani_gui_bookmarks.json")
CACHE = Path(__file__).with_name("cache")  # covers + last trending list, so the next start is instant
WATCHED_PCT = 80  # an episode counts as watched when mpv is closed at >= this percent

QUERY = """query($q:String,$s:[MediaSort]){Page(perPage:30){media(search:$q,type:ANIME,sort:$s){
id title{romaji english} episodes averageScore coverImage{large} description(asHtml:false)}}}"""


def load_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}  # first run or unreadable file: start empty rather than crash


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def trending_cache():  # (read, write) pair for App.load
    f = CACHE / "trending.json"

    def put(items):
        CACHE.mkdir(exist_ok=True)
        save_json(f, {"items": items})
    return (lambda: load_json(f).get("items")), put


def ranges(nums):  # [1,2,3,5] -> "1-3, 5"
    out = []
    for n in sorted(nums):
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


def anilist(q):
    body = json.dumps({"query": QUERY, "variables": {"q": q or None, "s": ["POPULARITY_DESC" if q else "TRENDING_DESC"]}})
    req = urllib.request.Request("https://graphql.anilist.co", body.encode(), {"Content-Type": "application/json", "User-Agent": UA})
    return json.load(urllib.request.urlopen(req, timeout=15))["data"]["Page"]["media"]


def cover(m):
    f = CACHE / f"{m['id']}.jpg"
    try:
        img = Image.open(f).convert("RGB")
    except Exception:  # not cached yet, or a half-written file: download again
        data = urllib.request.urlopen(urllib.request.Request(m["coverImage"]["large"], headers={"User-Agent": UA}), timeout=15).read()
        img = Image.open(io.BytesIO(data)).convert("RGB")
        try:
            CACHE.mkdir(exist_ok=True)
            f.write_bytes(data)
        except OSError:
            pass
    return img.resize((W, H), Image.LANCZOS)


def run_ani(args):
    """Download / ani-cli's own menu: these need a visible console."""
    subprocess.Popen([BASH, SCRIPT, *args], creationflags=subprocess.CREATE_NEW_CONSOLE, env=ENV)


# Playing takes two steps: ani-cli looks the stream up (~6 s, the slow part), then mpv opens it (~1 s). The window does the
# lookup ahead of time (App._prefetch), so Play only has to start mpv. For the lookup, ani-cli runs this script in place of
# mpv: it receives the final player arguments (referrer, subtitles, link) and prints them instead of playing.
CAPTURE = Path(tempfile.gettempdir()) / "ani_gui_mpv_capture.sh"  # the name must contain "mpv" so ani-cli treats it as mpv
CAPTURE_SRC = b'#!/usr/bin/env bash\necho "@@ANIARGS@@"\nfor a in "$@"; do echo "$a"; done\n'
MPV = shutil.which("mpv") or "mpv"
READY_TTL = 600  # seconds a looked-up stream link is trusted before it is looked up again


def resolve(title, ep, dub):
    """-> the mpv arguments for an episode without playing it. Raises RuntimeError with ani-cli's message on failure."""
    if not CAPTURE.exists():
        CAPTURE.write_bytes(CAPTURE_SRC)
    env = {**ENV, "ANI_CLI_PLAYER": "/tmp/" + CAPTURE.name, "ANI_CLI_NO_DETACH": "1", "ANI_CLI_EXIT_AFTER_PLAY": "1",
           "ANI_CLI_LOG": "0", "ANI_CLI_HIST_DIR": "/tmp/ani_gui_hist"}  # own history dir: a lookup is not a watch
    # shortcut: -S 1 uses ani-cli's first search hit for the romaji title, may be a sibling season; upgrade = pick from ani-cli's own list.
    p = subprocess.run([BASH, SCRIPT, "-S", "1", "-e", str(ep), *(["--dub"] if dub else []), title], capture_output=True,
                       text=True, stdin=subprocess.DEVNULL, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
                       encoding="utf-8", errors="replace", timeout=120)
    _, found, tail = p.stdout.partition("@@ANIARGS@@")
    if not found:
        msg = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", p.stdout + p.stderr)
        raise RuntimeError(" | ".join([l.strip() for l in msg.splitlines() if l.strip()][-3:]) or "ani-cli found no stream")
    return [l.rstrip("\r") for l in tail.splitlines() if l.strip()]



# --- drawing helpers (everything is rendered with Pillow at 3x and scaled down, so edges are smooth) ---
def font(px, bold=False):
    try:
        return ImageFont.truetype(r"C:\Windows\Fonts\seguisb.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf", px)
    except OSError:
        return ImageFont.load_default()


def blob(w, h, r, fill=None, grad=None, outline=None, ow=2, bg=BG):
    """Anti-aliased rounded rectangle on a solid background; fill is a color or grad=(left, right)."""
    s = 3
    mask = Image.new("L", (w * s, h * s), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w * s - 1, h * s - 1), r * s, fill=255)
    if grad:
        a, b = Image.new("RGB", (1, 1), grad[0]).getpixel((0, 0)), Image.new("RGB", (1, 1), grad[1]).getpixel((0, 0))
        strip = Image.new("RGB", (w, 1))
        for x in range(w):
            t = x / max(1, w - 1)
            strip.putpixel((x, 0), tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3)))
        layer = strip.resize((w * s, h * s))
    else:
        layer = Image.new("RGB", (w * s, h * s), fill or SURF)
    out = Image.new("RGB", (w * s, h * s), bg)
    out.paste(layer, (0, 0), mask)
    if outline:
        ring = Image.new("L", (w * s, h * s), 0)
        ImageDraw.Draw(ring).rounded_rectangle((0, 0, w * s - 1, h * s - 1), r * s, outline=255, width=ow * s)
        out.paste(Image.new("RGB", out.size, outline), (0, 0), ring)
    return out.resize((w, h), Image.LANCZOS)


def text_on(img, xy, text, f, fill, anchor="la"):
    ImageDraw.Draw(img).text(xy, text, font=f, fill=fill, anchor=anchor)


def pill_image(text, w, h, style, hover, bg):
    if style == "accent":
        img = blob(w, h, h // 2, grad=("#a07bff", "#f472b6") if hover else (ACC, ACC2), bg=bg)
    elif style == "ghost":
        img = blob(w, h, h // 2, fill=SURF2 if hover else SURF, outline=LINE, bg=bg)
    else:  # solid
        img = blob(w, h, h // 2, fill=LINE if hover else SURF2, bg=bg)
    if text in ("★", "☆"):  # bookmark toggle: the UI font has no star glyph, so use the symbol font
        ImageDraw.Draw(img).text((w / 2, h / 2), text, font=ImageFont.truetype(r"C:\Windows\Fonts\seguisym.ttf", 24),
                                 fill="#fbbf24" if text == "★" else DIM, anchor="mm")
    elif text.startswith("▶"):  # the UI font has no play glyph, so draw the triangle
        label, f = text[1:].strip(), font(15, True)
        x0 = (w - (12 + 10 + f.getlength(label))) / 2
        ImageDraw.Draw(img).polygon([(x0, h / 2 - 7), (x0, h / 2 + 7), (x0 + 12, h / 2)], fill=FG)
        text_on(img, (x0 + 22, h // 2 - 1), label, f, FG, "lm")
    else:
        text_on(img, (w // 2, h // 2 - 1), text, font(15, True), FG, "mm")
    return img


class Pill(tk.Label):
    """Rounded button rendered as an image, with hover state."""
    def __init__(self, parent, text, cmd, w=None, h=40, style="ghost", bg=BG):
        w = w or int(font(15, True).getlength(text)) + 40
        self.n = ImageTk.PhotoImage(pill_image(text, w, h, style, False, bg))
        self.o = ImageTk.PhotoImage(pill_image(text, w, h, style, True, bg))
        super().__init__(parent, image=self.n, bg=bg, bd=0, cursor="hand2")
        self.bind("<Button-1>", lambda e: cmd())
        self.bind("<Enter>", lambda e: self.configure(image=self.o))
        self.bind("<Leave>", lambda e: self.configure(image=self.n))


class SearchBar(tk.Frame):
    """Rounded search field: a Pillow background with a real Entry on top."""
    def __init__(self, parent, on_enter):
        super().__init__(parent, bg=BG, height=48)
        self.pack_propagate(False)
        self.bgl = tk.Label(self, bg=BG, bd=0)
        self.bgl.place(x=0, y=0)
        self.entry = tk.Entry(self, bg=SURF, fg=FG, insertbackground=FG, relief="flat", bd=0, highlightthickness=0,
                              font=("Segoe UI", 13))
        self.entry.bind("<Return>", lambda e: on_enter())
        self.entry.bind("<FocusIn>", lambda e: self._draw(True))
        self.entry.bind("<FocusOut>", lambda e: self._draw(False))
        self.bind("<Configure>", lambda e: self._draw(self.focus_get() is self.entry))
        self.focused, self.size = None, (0, 0)

    def _draw(self, focused):
        w, h = self.winfo_width(), self.winfo_height()
        if w < 60 or (focused, (w, h)) == (self.focused, self.size):
            return
        self.focused, self.size = focused, (w, h)
        img = blob(w, h, h // 2, fill=SURF, outline=ACC if focused else LINE, ow=2)
        d = ImageDraw.Draw(img)  # magnifier icon
        d.ellipse((20, 15, 32, 27), outline=DIM, width=2)
        d.line((30, 25, 36, 31), fill=DIM, width=2)
        self.ph = ImageTk.PhotoImage(img)
        self.bgl.configure(image=self.ph)
        self.entry.place(x=48, y=h // 2, width=w - 76, anchor="w")

    def get(self):
        return self.entry.get().strip()


class SubDub(tk.Label):
    """Segmented SUB | DUB switch."""
    def __init__(self, parent, on_change=lambda: None):
        self.dub, self.on_change = False, on_change
        self.imgs = [ImageTk.PhotoImage(self._img(d)) for d in (False, True)]
        super().__init__(parent, image=self.imgs[0], bg=BG, bd=0, cursor="hand2")
        self.bind("<Button-1>", self.flip)

    @staticmethod
    def _img(dub):
        w, h = 130, 40
        img = blob(w, h, h // 2, fill=SURF, outline=LINE)
        img.paste(blob(61, h - 6, (h - 6) // 2, grad=(ACC, ACC2), bg=SURF), (66 if dub else 3, 3))
        f = font(14, True)
        text_on(img, (33, h // 2 - 1), "SUB", f, DIM if dub else FG, "mm")
        text_on(img, (97, h // 2 - 1), "DUB", f, FG if dub else DIM, "mm")
        return img

    def flip(self, _e=None):
        self.dub = not self.dub
        self.configure(image=self.imgs[self.dub])
        self.on_change()


def poster_image(img, m, h, hover, marked=False):
    """Rounded poster with score badge, watched-progress bar and a hover ring."""
    w_, h_ = img.size
    s = 3
    base = ImageEnhance.Brightness(img).enhance(1.07 if hover else 1.0).resize((w_ * s, h_ * s), Image.LANCZOS).convert("RGBA")
    if m.get("averageScore"):  # translucent badge, top-left
        badge = Image.new("RGBA", base.size, (0, 0, 0, 0))
        ImageDraw.Draw(badge).rounded_rectangle((10 * s, 10 * s, 62 * s, 32 * s), 11 * s, fill=(10, 10, 15, 200))
        base = Image.alpha_composite(base, badge)
        d = ImageDraw.Draw(base)
        d.text((22 * s, 21 * s), "★", font=ImageFont.truetype(r"C:\Windows\Fonts\seguisym.ttf", 13 * s), fill="#fbbf24", anchor="lm")
        d.text((34 * s, 21 * s), str(m["averageScore"]), font=font(13 * s, True), fill=FG, anchor="lm")
    if marked:  # gold star in a dark circle, top-right
        badge = Image.new("RGBA", base.size, (0, 0, 0, 0))
        ImageDraw.Draw(badge).ellipse(((w_ - 42) * s, 10 * s, (w_ - 10) * s, 42 * s), fill=(10, 10, 15, 200))
        base = Image.alpha_composite(base, badge)
        ImageDraw.Draw(base).text(((w_ - 26) * s, 26 * s), "★", font=ImageFont.truetype(r"C:\Windows\Fonts\seguisym.ttf", 15 * s),
                                  fill="#fbbf24", anchor="mm")
    if h and m.get("episodes"):  # progress bar along the bottom
        d = ImageDraw.Draw(base)
        frac = min(1.0, len(h["watched"]) / m["episodes"])
        x1, x2, y = 12 * s, (w_ - 12) * s, (h_ - 12) * s
        d.rounded_rectangle((x1, y, x2, y + 5 * s), 3 * s, fill=(255, 255, 255, 70))
        if frac > 0:
            d.rounded_rectangle((x1, y, x1 + (x2 - x1) * frac, y + 5 * s), 3 * s, fill=ACC2)
    mask = Image.new("L", base.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, base.width - 1, base.height - 1), 18 * s, fill=255)
    out = Image.new("RGB", base.size, BG)
    out.paste(base.convert("RGB"), (0, 0), mask)
    if hover:
        ring = Image.new("L", base.size, 0)
        ImageDraw.Draw(ring).rounded_rectangle((0, 0, base.width - 1, base.height - 1), 18 * s, outline=255, width=3 * s)
        out.paste(Image.new("RGB", base.size, ACC), (0, 0), ring)
    return out.resize((w_, h_), Image.LANCZOS)


def banner_image(img, m, title, w=PANEL_W, h=200):
    """Blurred backdrop, sharp poster and title/chips drawn on top, fading into the panel color."""
    bg = img.resize((w, int(img.height * w / img.width)), Image.LANCZOS)
    top = (bg.height - h) // 2
    bg = ImageEnhance.Brightness(bg.crop((0, top, w, top + h)).filter(ImageFilter.GaussianBlur(12))).enhance(0.55)
    fade = Image.linear_gradient("L").resize((w, h)).point(lambda v: 0 if v < 130 else (v - 130) * 255 // 125)
    bg = Image.composite(Image.new("RGB", (w, h), SURF), bg, fade)
    pw, ph = 108, 156
    pm = Image.new("L", (pw * 3, ph * 3), 0)
    ImageDraw.Draw(pm).rounded_rectangle((0, 0, pw * 3 - 1, ph * 3 - 1), 42, fill=255)
    bg.paste(img.resize((pw, ph), Image.LANCZOS), (20, 22), pm.resize((pw, ph), Image.LANCZOS))
    f = font(20, True)
    lines, cur = [], ""
    for word in title.split():  # greedy wrap into the space right of the poster
        if cur and f.getlength(cur + " " + word) > w - 150 - 16:
            lines.append(cur)
            cur = word
        else:
            cur = (cur + " " + word).strip()
    lines.append(cur)
    for n, l in enumerate(lines[:4]):
        text_on(bg, (144, 26 + n * 27), l, f, FG)
    chips = [("★", str(m["averageScore"]))] if m.get("averageScore") else []
    chips.append(("", f"{m['episodes']} eps" if m.get("episodes") else "? eps"))
    x, cf, sf = 144, font(13, True), ImageFont.truetype(r"C:\Windows\Fonts\seguisym.ttf", 13)
    for star, label in chips:
        cw = int(cf.getlength(label)) + (36 if star else 22)
        bg.paste(blob(cw, 26, 13, fill=SURF2, bg=SURF), (x, 22 + 156 - 26))
        if star:
            text_on(bg, (x + 11, 22 + 156 - 14), star, sf, "#fbbf24", "lm")
        text_on(bg, (x + (25 if star else 11), 22 + 156 - 14), label, cf, FG, "lm")
        x += cw + 8
    return bg


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.withdraw()  # build the whole window first so it never flashes empty
        self.title("Ani")
        self.geometry("1320x800")
        self.minsize(980, 620)
        try:
            self.iconbitmap(str(Path(__file__).with_name("ani.ico")))
        except tk.TclError:
            pass  # icon file missing: keep the default feather
        self.configure(bg=BG)
        self.imgs, self.pils, self.cards, self.items, self.sel, self.gen, self.status = [], [], [], [], None, 0, None
        self.cols = 0
        self.hist = load_json(HIST_FILE)
        self.marks = load_json(MARK_FILE)
        self.pool = ThreadPoolExecutor(8)  # cover download + poster drawing, off the UI thread
        self.rpool = ThreadPoolExecutor(2)  # stream lookups (heavy: many small processes), kept apart from the covers
        self.ready, self.pending, self.cur, self._pf = {}, {}, None, None  # looked-up streams, running lookups, open panel, timer
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._style()
        self._top()
        self._body()
        self._chrome()
        self.deiconify()
        self.after(30, self._pump)
        self.search()

    def _close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.rpool.shutdown(wait=False, cancel_futures=True)
        self.destroy()

    def _chrome(self):  # dark title bar on Windows 10/11; harmless if unsupported
        try:
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)
        except Exception:
            pass

    def _style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.layout("Slim.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        st.configure("Slim.Vertical.TScrollbar", troughcolor=BG, background=SURF2, bordercolor=BG, lightcolor=SURF2,
                     darkcolor=SURF2, gripcount=0, width=8)
        st.map("Slim.Vertical.TScrollbar", background=[("active", LINE)])

    def _top(self):
        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", padx=24, pady=(18, 6))
        self.logo = ImageTk.PhotoImage(blob(44, 44, 14, grad=(ACC, ACC2)))
        tk.Label(bar, image=self.logo, bg=BG, bd=0).pack(side="left")
        tk.Label(bar, text="ani", bg=BG, fg=FG, font=("Segoe UI Semibold", 20)).pack(side="left", padx=(10, 24))
        Pill(bar, "Continue", self.continue_watching).pack(side="right")
        Pill(bar, "History", self.show_history).pack(side="right", padx=10)
        Pill(bar, "Bookmarks", self.show_bookmarks).pack(side="right")
        self.sd = SubDub(bar, self._schedule_prefetch)
        self.sd.pack(side="right", padx=(0, 10))
        self.search_bar = SearchBar(bar, self.search)
        self.search_bar.pack(side="left", fill="x", expand=True, padx=(0, 16))
        self.search_bar.entry.focus()

    def _body(self):
        main = tk.Frame(self, bg=BG)
        main.pack(fill="both", expand=True, padx=24, pady=(8, 20))
        self.side = tk.Frame(main, bg=SURF, width=PANEL_W)
        self.side.pack(side="right", fill="y", padx=(20, 0))
        self.side.pack_propagate(False)
        left = tk.Frame(main, bg=BG)
        left.pack(side="left", fill="both", expand=True)
        self.heading = tk.Label(left, text="", bg=BG, fg=FG, font=("Segoe UI Semibold", 17), anchor="w")
        self.heading.pack(fill="x", pady=(0, 6))
        wrap = tk.Frame(left, bg=BG)
        wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0)
        sb = ttk.Scrollbar(wrap, style="Slim.Vertical.TScrollbar", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.grid_f = tk.Frame(self.canvas, bg=BG)
        self.win = self.canvas.create_window((0, 0), window=self.grid_f, anchor="nw")
        self.grid_f.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._resized)
        self.bind_all("<MouseWheel>", lambda e: self.canvas.yview_scroll(-e.delta // 120 * 2, "units"))
        self._empty_panel()

    def _empty_panel(self):
        for w in self.side.winfo_children():
            w.destroy()
        self.status = None
        tk.Label(self.side, text="Pick a title", bg=SURF, fg=FG, font=("Segoe UI Semibold", 15)).pack(pady=(220, 4))
        tk.Label(self.side, text="Details, episodes and your\nwatch progress show up here.", bg=SURF, fg=DIM,
                 font=("Segoe UI", 10), justify="center").pack()

    # --- grid ---
    def _resized(self, e):
        self.canvas.itemconfigure(self.win, width=e.width)
        cols = max(1, e.width // (W + GAP))
        if cols != self.cols:
            self.cols = cols
            self._layout()

    def _layout(self):
        for i, f in enumerate(self.cards):
            f.grid(row=i // self.cols, column=i % self.cols, padx=GAP // 2, pady=GAP // 2, sticky="n")

    def search(self):
        q = self.search_bar.get()
        self.load(lambda: anilist(q), f"Results for “{q}”" if q else "Trending now", None if q else trending_cache())

    def show_history(self):
        recent = sorted(self.hist.values(), key=lambda h: -h["ts"])
        self.load(lambda: [h["media"] for h in recent], "Your history")

    def show_bookmarks(self):
        marked = sorted(self.marks.values(), key=lambda b: -b["ts"])
        self.load(lambda: [b["media"] for b in marked], "Your bookmarks")

    def load(self, fetch, heading, cache=None):
        """fetch() -> list of media. cache = (read, write): show the cached list at once, then refresh it in the background."""
        self.gen += 1
        gen = self.gen
        self.heading.configure(text=heading)
        for w in self.grid_f.winfo_children():
            w.destroy()
        self.imgs, self.pils, self.cards, self.items = [], [], [], []
        self.canvas.yview_moveto(0)
        tk.Label(self.grid_f, text="Loading…", bg=BG, fg=DIM, font=("Segoe UI", 12)).grid(pady=40, padx=8)

        def one(i, m):
            if self.gen != gen:
                return  # user already searched something else
            try:
                img = cover(m)
                k = str(m["id"])
                Q.put(("cover", gen, (i, m["id"], img, poster_image(img, m, self.hist.get(k), False, k in self.marks))))
            except Exception:
                pass  # no cover: the card keeps its empty placeholder

        def show(items):
            Q.put(("items", gen, items))
            for i, m in enumerate(items):
                self.pool.submit(one, i, m)

        def work():
            shown = cache[0]() if cache else None
            if shown:
                show(shown)
            try:
                items = fetch()
            except Exception as e:
                if not shown:
                    Q.put(("err", gen, str(e)))
                return
            if cache:
                cache[1](items)
            if [m["id"] for m in items] != [m["id"] for m in shown or []]:
                show(items)  # fresh list differs from the cached one
        self.pool.submit(work)

    def _pump(self):
        try:
            while True:
                kind, gen, data = Q.get_nowait()
                if gen is not None and gen != self.gen:
                    continue  # stale result from an older search
                getattr(self, "_on_" + kind)(data)
        except queue.Empty:
            pass
        self.after(60, self._pump)

    def _on_prefetch(self, data):
        m, ep = data
        if not m["episodes"] or ep <= m["episodes"]:
            self._prefetch(m, ep)

    def _schedule_prefetch(self):  # debounce: only look up once the user stops clicking around
        if self._pf:
            self.after_cancel(self._pf)
        self._pf = self.after(700, self._do_prefetch)

    def _do_prefetch(self):
        if not self.cur:
            return
        m, epv = self.cur
        try:
            self._prefetch(m, int(epv.get()))
        except ValueError:
            pass

    def _prefetch(self, m, ep):
        key = (m["id"], ep, self.sd.dub)
        hit, fut = self.ready.get(key), self.pending.get(key)
        if (hit and time.time() - hit[0] < READY_TTL) or (fut and not fut.done()):
            return

        def job():
            try:
                self.ready[key] = (time.time(), resolve(m["title"]["romaji"], ep, key[2]))
            except Exception:
                pass  # Play will look it up again and show the error then
        self.pending[key] = self.rpool.submit(job)

    def play_ep(self, m, n):
        key = (m["id"], n, self.sd.dub)

        def get_args(fresh):
            if not fresh:
                hit = self.ready.get(key)
                if hit and time.time() - hit[0] < READY_TTL:
                    return hit[1]  # looked up ahead of time: instant
                fut = self.pending.get(key)
                if fut and not fut.done():
                    Q.put(("status", None, "Finding the stream…"))
                    fut.result()  # a lookup is already running, wait for it instead of starting a second one
                    hit = self.ready.get(key)
                    if hit:
                        return hit[1]
            Q.put(("status", None, "Finding the stream…"))
            args = resolve(m["title"]["romaji"], n, key[2])
            self.ready[key] = (time.time(), args)
            return args

        def work():
            for fresh in (False, True):  # second round: the saved link had gone stale, look it up again
                try:
                    args = get_args(fresh)
                except Exception as e:
                    Q.put(("status", None, "Failed: " + str(e)))
                    return
                Q.put(("status", None, "Playing…"))
                p = subprocess.Popen([MPV, "--force-window=immediate", "--ytdl=no", *args], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                     errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
                nxt = threading.Timer(45, lambda: Q.put(("prefetch", None, (m, n + 1))))  # next episode looks itself up meanwhile
                nxt.daemon = True  # must not keep Python alive after the window is closed
                nxt.start()
                out = p.communicate()[0]
                pct = [int(x) for x in re.findall(r"\((\d+)%\)", out)]
                if pct or p.returncode == 0:
                    break
                self.ready.pop(key, None)
            else:
                lines = [l.strip() for l in out.replace("\r", "\n").split("\n") if l.strip() and not l.startswith("AV:")]
                Q.put(("status", None, "Failed: " + (" | ".join(lines[-3:]) or "mpv stopped before playing")))
                return
            if p.returncode == 0 and pct and pct[-1] >= WATCHED_PCT:
                Q.put(("watched", None, (m, n)))
            Q.put(("status", None, "Finished"))
        threading.Thread(target=work, daemon=True).start()

    def _start_play(self, m, n):
        self.status.configure(text="Starting…", fg=DIM)
        hh = self.hist.setdefault(str(m["id"]), {"media": m, "watched": [], "last": n, "ts": 0})
        hh["last"], hh["ts"] = n, time.time()  # remember where you are even if you stop early
        save_json(HIST_FILE, self.hist)
        self.play_ep(m, n)

    def continue_watching(self):
        if not self.hist:
            run_ani(["-c"])  # nothing watched in this window yet: ani-cli's own menu
            return
        m = max(self.hist.values(), key=lambda h: h["ts"])["media"]
        self.select(m)  # opens the panel on the next episode to watch
        self._start_play(m, int(self.cur[1].get()))

    def _on_status(self, msg):
        if self.status:
            self.status.configure(text=msg[:300], fg=BAD if msg.startswith("Failed") else DIM)

    def _on_watched(self, data):
        m, ep = data
        h = self.hist.setdefault(str(m["id"]), {"media": m, "watched": [], "last": ep, "ts": 0})
        h["watched"] = sorted(set(h["watched"]) | {ep})
        h["ts"] = time.time()
        save_json(HIST_FILE, self.hist)
        for i, it in enumerate(self.items):  # redraw that poster's progress bar
            if it["id"] == m["id"] and i < len(self.pils) and self.pils[i]:
                self._set_poster(i)
        if self.sel == m["id"]:
            self.select(m)  # refresh the panel so the watched list and default episode update

    def _on_err(self, msg):
        for w in self.grid_f.winfo_children():
            w.destroy()
        tk.Label(self.grid_f, text="Couldn't load: " + msg, bg=BG, fg=BAD, font=("Segoe UI", 11)).grid(pady=40, padx=8)

    def _on_items(self, items):
        for w in self.grid_f.winfo_children():
            w.destroy()
        self.items, self.cards, self.pils, self.imgs = items, [], [None] * len(items), [None] * len(items)
        if not items:
            tk.Label(self.grid_f, text="Nothing here yet", bg=BG, fg=DIM, font=("Segoe UI", 12)).grid(pady=40, padx=8)
        for i, m in enumerate(items):
            f = tk.Frame(self.grid_f, bg=BG, cursor="hand2")
            pic = tk.Label(f, bg=BG, bd=0, width=W // 7, height=H // 15)
            pic.pack()
            h = self.hist.get(str(m["id"]))
            title = m["title"]["english"] or m["title"]["romaji"]
            tk.Label(f, text=title, bg=BG, fg=FG, wraplength=W, justify="left", anchor="nw", height=2,
                     font=("Segoe UI Semibold", 10)).pack(fill="x", pady=(8, 0))
            sub = f"Ep {h['last']}  ·  {len(h['watched'])} watched" if h else (f"{m['episodes']} episodes" if m["episodes"] else "Ongoing")
            tk.Label(f, text=sub, bg=BG, fg=ACC2 if h else DIM, anchor="w", font=("Segoe UI", 9)).pack(fill="x")
            f.pic = pic
            self.cards.append(f)
            for w in (f, *f.winfo_children()):
                w.bind("<Button-1>", lambda e, m=m: self.select(m))
                w.bind("<Enter>", lambda e, i=i: self._hover(i, True))
                w.bind("<Leave>", lambda e, i=i: self._hover(i, False))
        if self.cols:
            self._layout()

    def _poster(self, i, hover):
        m = self.items[i]
        k = str(m["id"])
        return ImageTk.PhotoImage(poster_image(self.pils[i], m, self.hist.get(k), hover, k in self.marks))

    def _show_poster(self, i, n):
        self.imgs[i] = [n, None]  # keep references or tk drops the images; hover variant is built on first hover
        self.cards[i].pic.configure(image=n, width=W, height=H)

    def _set_poster(self, i):  # redraw after history/bookmark changes
        self._show_poster(i, self._poster(i, False))

    def _hover(self, i, on):
        if i >= len(self.imgs) or not self.imgs[i]:
            return
        if on and self.imgs[i][1] is None:
            self.imgs[i][1] = self._poster(i, True)
        self.cards[i].pic.configure(image=self.imgs[i][1 if on else 0])

    def _on_cover(self, data):
        i, mid, img, rendered = data
        if i < len(self.items) and self.items[i]["id"] == mid:  # list may have been replaced by a fresher one meanwhile
            self.pils[i] = img
            self._show_poster(i, ImageTk.PhotoImage(rendered))

    # --- detail panel ---
    def toggle_mark(self, m):
        k = str(m["id"])
        if k in self.marks:
            del self.marks[k]
        else:
            self.marks[k] = {"media": m, "ts": time.time()}
        save_json(MARK_FILE, self.marks)
        for i, it in enumerate(self.items):  # update the star on that poster
            if it["id"] == m["id"] and i < len(self.pils) and self.pils[i]:
                self._set_poster(i)
        self.select(m)

    def select(self, m):
        self.sel = m["id"]
        h = self.hist.get(str(m["id"]))
        for w in self.side.winfo_children():
            w.destroy()
        title = m["title"]["english"] or m["title"]["romaji"]
        eps = m["episodes"] or 0
        idx = next((i for i, it in enumerate(self.items) if it["id"] == m["id"]), None)
        pad = {"padx": 22}
        if idx is not None and idx < len(self.pils) and self.pils[idx]:
            self.banner = ImageTk.PhotoImage(banner_image(self.pils[idx], m, title))
            tk.Label(self.side, image=self.banner, bg=SURF, bd=0).pack()
        else:  # cover not loaded yet
            tk.Label(self.side, text=title, bg=SURF, fg=FG, wraplength=PANEL_W - 44, justify="left",
                     font=("Segoe UI Semibold", 16)).pack(anchor="w", pady=(24, 8), **pad)
        desc = re.sub(r"<[^>]+>|\s+", " ", m["description"] or "").strip()
        tk.Label(self.side, text=textwrap.shorten(desc, 330, placeholder="…") or "No synopsis available.", bg=SURF, fg=DIM,
                 wraplength=PANEL_W - 44, justify="left", font=("Segoe UI", 10)).pack(anchor="w", pady=(4, 12), **pad)

        start = 1
        if h:  # watch progress
            self.prog = ImageTk.PhotoImage(self._progress(PANEL_W - 44, 8, min(1.0, len(h["watched"]) / eps) if eps else 0))
            tk.Label(self.side, text=f"Watched {ranges(h['watched']) or 'nothing yet'}   ·   last: ep {h['last']}", bg=SURF,
                     fg=FG, wraplength=PANEL_W - 44, justify="left", font=("Segoe UI Semibold", 10)).pack(anchor="w", **pad)
            tk.Label(self.side, image=self.prog, bg=SURF, bd=0).pack(anchor="w", pady=(6, 12), **pad)
            start = min(h["last"] + 1 if h["last"] in h["watched"] else h["last"], eps or 9999)  # resume

        tk.Label(self.side, text="EPISODE", bg=SURF, fg=DIM, font=("Segoe UI Semibold", 9)).pack(anchor="w", **pad)
        row = tk.Frame(self.side, bg=SURF)
        row.pack(fill="x", pady=(6, 14), **pad)
        epv = tk.StringVar(value=str(start))
        self.cur = (m, epv)
        epv.trace_add("write", lambda *_: self._schedule_prefetch())

        def step(d):
            try:
                n = int(epv.get())
            except ValueError:
                n = start
            epv.set(str(max(1, min(eps or 9999, n + d))))
        Pill(row, "−", lambda: step(-1), w=44, h=44, style="solid", bg=SURF).pack(side="left")
        tk.Entry(row, textvariable=epv, justify="center", bg=SURF2, fg=FG, insertbackground=FG, relief="flat", bd=0,
                 highlightthickness=0, font=("Segoe UI Semibold", 16), width=6).pack(side="left", padx=10, ipady=8)
        Pill(row, "+", lambda: step(1), w=44, h=44, style="solid", bg=SURF).pack(side="left")
        if eps:
            tk.Label(row, text=f"of {eps}", bg=SURF, fg=DIM, font=("Segoe UI", 10)).pack(side="left", padx=10)

        def args():
            return ["-S", "1", "-e", epv.get(), *(["--dub"] if self.sd.dub else []), m["title"]["romaji"]]

        def play():
            try:
                n = int(epv.get())
            except ValueError:
                self.status.configure(text="Enter an episode number.", fg=BAD)
                return
            self._start_play(m, n)

        top = tk.Frame(self.side, bg=SURF)
        top.pack(fill="x", pady=(0, 8), **pad)
        Pill(top, "▶  Play", play, w=PANEL_W - 44 - 60, h=50, style="accent", bg=SURF).pack(side="left")
        Pill(top, "★" if str(m["id"]) in self.marks else "☆", lambda: self.toggle_mark(m), w=50, h=50, style="solid",
             bg=SURF).pack(side="right")
        Pill(self.side, "Download", lambda: run_ani(["-d", *args()]), w=PANEL_W - 44, h=44, style="ghost",
             bg=SURF).pack(**pad)
        self.status = tk.Label(self.side, text="", bg=SURF, fg=DIM, wraplength=PANEL_W - 44, justify="left", font=("Segoe UI", 9))
        self.status.pack(anchor="w", pady=12, **pad)
        self._schedule_prefetch()  # start looking the stream up while the user reads

    @staticmethod
    def _progress(w, h, frac):
        img = blob(w, h, h // 2, fill=SURF2, bg=SURF)
        if frac > 0:
            img.paste(blob(max(h, int(w * frac)), h, h // 2, grad=(ACC, ACC2), bg=SURF2), (0, 0))
        return img


if __name__ == "__main__":
    if not ANI:
        raise SystemExit("ani-cli not found on PATH")
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on high-DPI screens
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("JanGHub.Ani")  # own taskbar icon, not python's
    except Exception:
        pass
    App().mainloop()
