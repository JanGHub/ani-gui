"""ani_gui: desktop window for ani-cli. Search/trending via AniList, play/download/continue via ani-cli + mpv.
Click a poster to open its page with every episode as a tile. Remembers last episode + watched episodes
in ani_gui_history.json.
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


def resume_ep(m, h):
    """The episode to open a show's page on: next unwatched one, or 1 if never started."""
    eps = m["episodes"] or 9999
    if not h:
        return 1
    return min(h["last"] + 1 if h["last"] in h["watched"] else h["last"], eps)


def episode_count(m, h, real=None):
    """How many episode tiles to show. AniList sometimes doesn't know the total for an airing show (episodes=None);
    use the real released count once ani-cli has told us (see latest_real_episode), else a rough guess until then."""
    if m["episodes"]:
        return m["episodes"]
    if real:
        return real
    last = h["last"] if h else 0
    return max(12, last + 1)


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


THUMB_W, THUMB_H = 136, 76  # episode row thumbnail size, 16:9 — big enough to read as a real preview
EP_QUERY = "query($id:Int){Media(id:$id){streamingEpisodes{title thumbnail}}}"


def streaming_thumbs(media_id):
    """-> {episode_number: thumbnail_url} from AniList's streamingEpisodes (real episode-art where a show has it).
    Episode numbers aren't a real field there, so this is read out of the title text; falls back to listing order."""
    body = json.dumps({"query": EP_QUERY, "variables": {"id": media_id}})
    req = urllib.request.Request("https://graphql.anilist.co", body.encode(), {"Content-Type": "application/json", "User-Agent": UA})
    eps = json.load(urllib.request.urlopen(req, timeout=15))["data"]["Media"]["streamingEpisodes"] or []
    out = {}
    for i, e in enumerate(eps, 1):
        if not e.get("thumbnail"):
            continue
        found = re.search(r"\b(\d+)\b", e.get("title") or "")
        out[int(found.group(1)) if found else i] = e["thumbnail"]
    return out


def episode_thumb(media_id, n, url):
    f = CACHE / f"ep_{media_id}_{n}.jpg"
    try:
        return Image.open(f).convert("RGB")
    except Exception:
        data = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=15).read()
        img = Image.open(io.BytesIO(data)).convert("RGB")
        try:
            CACHE.mkdir(exist_ok=True)
            f.write_bytes(data)
        except OSError:
            pass
        return img


def fallback_thumb(poster, n):
    """No real episode art for this one: fake a "frame" by panning across the poster, varied per episode so the
    list still reads as distinct rows rather than one image repeated."""
    pw, ph = poster.size
    ch = max(1, int(pw * THUMB_H / THUMB_W))
    y0 = (n * 37) % max(1, ph - ch) if ph > ch else 0
    return poster.crop((0, y0, pw, y0 + ch))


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


def latest_real_episode(title, dub):
    """-> the real highest released episode number for an ongoing show, or None. ani-cli's own "-e -1" resolves to
    the last entry of its real episode list, which it embeds in the player's --force-media-title mpv argument."""
    for a in resolve(title, -1, dub):
        found = re.search(r"--force-media-title=.*Episode (\d+)$", a)
        if found:
            return int(found.group(1))
    return None


# --- drawing helpers (everything is rendered with Pillow at 3x and scaled down, so edges are smooth) ---
def font(px, bold=False):
    try:
        return ImageFont.truetype(r"C:\Windows\Fonts\seguisb.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf", px)
    except OSError:
        return ImageFont.load_default()


def symbol(px):
    return ImageFont.truetype(r"C:\Windows\Fonts\seguisym.ttf", px)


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
        ImageDraw.Draw(img).text((w / 2, h / 2), text, font=symbol(24), fill="#fbbf24" if text == "★" else DIM, anchor="mm")
    elif text.startswith("▶") or text.startswith("←"):  # the UI font has no play/arrow glyph, so draw it
        label, f = text[1:].strip(), font(15, True)
        tw = f.getlength(label)
        x0 = (w - (12 + 10 + tw)) / 2 if text[0] == "▶" else 18
        if text[0] == "▶":
            ImageDraw.Draw(img).polygon([(x0, h / 2 - 7), (x0, h / 2 + 7), (x0 + 12, h / 2)], fill=FG)
            text_on(img, (x0 + 22, h // 2 - 1), label, f, FG, "lm")
        else:
            ImageDraw.Draw(img).line([(x0 + 10, h / 2 - 7), (x0, h / 2), (x0 + 10, h / 2 + 7)], fill=FG, width=2, joint="curve")
            text_on(img, (x0 + 20, h // 2 - 1), label, f, FG, "lm")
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


def logo_image(size):
    """App mark: gradient rounded square with a centered play triangle, echoing the episode-row play badge."""
    img = blob(size, size, round(size * 0.32), grad=(ACC, ACC2))
    r = size * 0.24
    cx, cy = size / 2 + size * 0.03, size / 2
    ImageDraw.Draw(img).polygon([(cx - r * 0.55, cy - r), (cx - r * 0.55, cy + r), (cx + r * 1.05, cy)], fill="white")
    return img


def continue_card_image(poster, title, ep, hover):
    """Small card for the top bar: poster thumb + title + the episode it'll resume on."""
    w, h = 250, 56
    img = blob(w, h, 16, fill=SURF2 if hover else SURF, outline=LINE)
    pw, ph = 40, 40
    pm = Image.new("L", (pw * 3, ph * 3), 0)
    ImageDraw.Draw(pm).rounded_rectangle((0, 0, pw * 3 - 1, ph * 3 - 1), 10 * 3, fill=255)
    img.paste(poster.resize((pw, ph), Image.LANCZOS), (8, (h - ph) // 2), pm.resize((pw, ph), Image.LANCZOS))
    tx = 8 + pw + 12
    text_on(img, (tx, 17), "CONTINUE WATCHING", font(9, True), ACC2, "lm")
    text_on(img, (tx, 36), textwrap.shorten(title, 20, placeholder="…") + f" · Ep {ep}", font(12, True), FG, "lm")
    return img


class ContinueCard(tk.Label):
    """Replaces separate Continue/History buttons: shows the most recently watched show; click to jump back in."""
    def __init__(self, parent, cmd):
        super().__init__(parent, bg=BG, bd=0, cursor="hand2")
        self.n_img = self.h_img = None
        self.bind("<Button-1>", lambda e: cmd())
        self.bind("<Enter>", lambda e: self.h_img and self.configure(image=self.h_img))
        self.bind("<Leave>", lambda e: self.n_img and self.configure(image=self.n_img))

    def update_card(self, poster, title, ep):
        self.n_img = ImageTk.PhotoImage(continue_card_image(poster, title, ep, False))
        self.h_img = ImageTk.PhotoImage(continue_card_image(poster, title, ep, True))
        self.configure(image=self.n_img)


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
        d.text((22 * s, 21 * s), "★", font=symbol(13 * s), fill="#fbbf24", anchor="lm")
        d.text((34 * s, 21 * s), str(m["averageScore"]), font=font(13 * s, True), fill=FG, anchor="lm")
    if marked:  # gold star in a dark circle, top-right
        badge = Image.new("RGBA", base.size, (0, 0, 0, 0))
        ImageDraw.Draw(badge).ellipse(((w_ - 42) * s, 10 * s, (w_ - 10) * s, 42 * s), fill=(10, 10, 15, 200))
        base = Image.alpha_composite(base, badge)
        ImageDraw.Draw(base).text(((w_ - 26) * s, 26 * s), "★", font=symbol(15 * s), fill="#fbbf24", anchor="mm")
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


def hero_image(img, m, title, w):
    """Wide hero for a show's page: blurred backdrop, big sharp poster, title and info chips."""
    pw, ph = 196, 284
    h = ph + 64
    bg = img.resize((w, max(h, round(img.height * w / img.width))), Image.LANCZOS)
    top = (bg.height - h) // 2
    bg = ImageEnhance.Brightness(bg.crop((0, top, w, top + h)).filter(ImageFilter.GaussianBlur(18))).enhance(0.4)
    fade = Image.linear_gradient("L").resize((w, h)).point(lambda v: 0 if v < 100 else (v - 100) * 255 // 155)
    bg = Image.composite(Image.new("RGB", (w, h), SURF), bg, fade)
    mask = Image.new("L", (w * 3, h * 3), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w * 3 - 1, h * 3 - 1), 26 * 3, fill=255)
    bg = Image.composite(bg, Image.new("RGB", (w, h), BG), mask.resize((w, h), Image.LANCZOS))

    px, py = 32, (h - ph) // 2
    pm = Image.new("L", (pw * 3, ph * 3), 0)
    ImageDraw.Draw(pm).rounded_rectangle((0, 0, pw * 3 - 1, ph * 3 - 1), 54, fill=255)
    bg.paste(img.resize((pw, ph), Image.LANCZOS), (px, py), pm.resize((pw, ph), Image.LANCZOS))

    tx = px + pw + 36
    f = font(27, True)
    lines, cur = [], ""
    for word in title.split():  # greedy wrap into the space right of the poster
        if cur and f.getlength(cur + " " + word) > w - tx - 32:
            lines.append(cur)
            cur = word
        else:
            cur = (cur + " " + word).strip()
    lines.append(cur)
    ty = py + 4
    for l in lines[:3]:
        text_on(bg, (tx, ty), l, f, FG)
        ty += 35

    chips = ([("★", str(m["averageScore"]))] if m.get("averageScore") else []) + \
            [("", f"{m['episodes']} episodes" if m.get("episodes") else "Ongoing")]
    cx, cy, cf, sf = tx, ty + 8, font(14, True), symbol(14)
    for star, label in chips:
        cw = int(cf.getlength(label)) + (40 if star else 26)
        bg.paste(blob(cw, 30, 15, fill=SURF2, bg=SURF), (cx, cy))
        if star:
            text_on(bg, (cx + 14, cy + 15), star, sf, "#fbbf24", "lm")
        text_on(bg, (cx + (28 if star else 14), cy + 15), label, cf, FG, "lm")
        cx += cw + 10
    return bg


def progress_image(w, h, frac):
    img = blob(w, h, h // 2, fill=SURF2, bg=SURF)
    if frac > 0:
        img.paste(blob(max(h, int(w * frac)), h, h // 2, grad=(ACC, ACC2), bg=SURF2), (0, 0))
    return img


ROWH = 96  # episode row height (tall enough to hold the bigger thumbnail)


def episode_row_image(w, n, kind, hover, thumb=None):
    """A full-width episode row: 'watched' (gradient fill + check), 'next' (accent ring, up next), 'plain'.
    thumb, if given, is a PIL image (real episode art or a fallback poster crop), shown with a play/check
    badge baked into it so it reads as a clickable preview rather than a flat icon."""
    if kind == "watched":
        img = blob(w, ROWH, 20, grad=("#a07bff", "#f472b6") if hover else (ACC, ACC2))
        fg = FG
    elif kind == "next":
        img = blob(w, ROWH, 20, fill=LINE if hover else SURF2, outline=ACC, ow=2)
        fg = FG
    else:
        img = blob(w, ROWH, 20, fill=LINE if hover else SURF2)
        fg = DIM

    tx = 28
    if thumb is not None:
        tw, th = THUMB_W, THUMB_H
        tx0, ty = 14, (ROWH - th) // 2
        t = thumb.resize((tw, th), Image.LANCZOS)
        if kind == "watched":
            t = ImageEnhance.Brightness(t).enhance(0.55)  # dim the ones already seen
        ov = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        cx, cy, r = tw / 2, th / 2, min(tw, th) * 0.27
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(12, 12, 18, 170))
        if kind == "watched":
            d.text((cx, cy), "✓", font=symbol(int(r * 1.3)), fill=(255, 255, 255, 235), anchor="mm")
        else:
            tr = r * 0.48
            d.polygon([(cx - tr * 0.6, cy - tr), (cx - tr * 0.6, cy + tr), (cx + tr * 1.15, cy)], fill=(255, 255, 255, 235))
        t = Image.alpha_composite(t.convert("RGBA"), ov).convert("RGB")
        tmask = Image.new("L", (tw * 3, th * 3), 0)
        ImageDraw.Draw(tmask).rounded_rectangle((0, 0, tw * 3 - 1, th * 3 - 1), 12 * 3, fill=255)
        img.paste(t, (tx0, ty), tmask.resize((tw, th), Image.LANCZOS))
        tx = tx0 + tw + 20

    text_on(img, (tx, ROWH // 2 - 1), f"Episode {n}", font(15, True), fg, "lm")
    if kind == "watched":
        ImageDraw.Draw(img).text((w - 30, ROWH // 2), "✓", font=symbol(18), fill=fg, anchor="mm")
    elif kind == "next":
        text_on(img, (w - 24, ROWH // 2 - 1), "Up next", font(11, True), ACC2, "rm")
    return img


class FlowCanvas(tk.Frame):
    """Scrollable area with an optional free-form header (packed) followed by either same-size tiles reflowed into
    a grid as the window resizes (browse grid), or full-width rows stacked top to bottom (episode list)."""
    def __init__(self, parent, tile_w, gap=GAP, vertical=False):
        super().__init__(parent, bg=BG)
        self.tile_w, self.gap, self.cols, self.n, self.vertical = tile_w, gap, 0, 0, vertical
        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0)
        sb = ttk.Scrollbar(self, style="Slim.Vertical.TScrollbar", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(self.canvas, bg=BG)
        self.header = tk.Frame(inner, bg=BG)
        self.header.pack(fill="x")
        self.tiles = tk.Frame(inner, bg=BG)
        self.tiles.pack(fill="x")
        self.win = self.canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._resized)
        self.canvas.bind("<Enter>", lambda e: self.canvas.bind_all("<MouseWheel>", self._wheel))
        self.canvas.bind("<Leave>", lambda e: self.canvas.unbind_all("<MouseWheel>"))

    def _wheel(self, e):
        self.canvas.yview_scroll(-e.delta // 120 * 2, "units")

    def _resized(self, e):
        self.canvas.itemconfigure(self.win, width=e.width)
        if self.vertical:
            # rows are baked to a fixed-width image at build time; shortcut: not re-wrapped on later resize.
            return
        cols = max(1, e.width // (self.tile_w + self.gap))
        if cols != self.cols:
            self.cols = cols
            self._layout()

    def set_tiles(self, frames):
        keep = set(frames)
        for w in self.tiles.winfo_children():  # drop stale widgets from a previous call, but not the new ones
            if w not in keep:
                w.destroy()
        self.n = len(frames)
        self.canvas.yview_moveto(0)
        if self.vertical:
            for f in frames:
                f.pack(fill="x", pady=self.gap // 2)
            self._frames = frames
            return
        for i, f in enumerate(frames):
            f.grid(row=0, column=0)  # placed for real in _layout once self.cols is known
        self._frames = frames
        if self.cols:
            self._layout()

    def _layout(self):
        for i, f in enumerate(getattr(self, "_frames", [])):
            f.grid(row=i // self.cols, column=i % self.cols, padx=self.gap // 2, pady=self.gap // 2, sticky="n")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.withdraw()  # build the whole window first so it never flashes empty
        self.title("CessAnime")
        self.geometry("1320x800")
        self.minsize(980, 620)
        try:
            self.iconbitmap(str(Path(__file__).with_name("ani.ico")))
        except tk.TclError:
            pass  # icon file missing: keep the default feather
        self.configure(bg=BG)
        self.imgs, self.pils, self.cards, self.items, self.gen, self.status = [], [], [], [], 0, None
        self.hist = load_json(HIST_FILE)
        self.marks = load_json(MARK_FILE)
        self.pool = ThreadPoolExecutor(8)  # cover download + poster drawing, off the UI thread
        self.rpool = ThreadPoolExecutor(2)  # stream lookups (heavy: many small processes), kept apart from the covers
        self.ready, self.pending, self.cur, self._pf = {}, {}, None, None  # looked-up streams, running lookups, open show+ep, timer
        self.real_eps = {}  # id -> (timestamp, real released-episode count) for airing shows
        self._cc_posters = {}  # id -> PIL poster, so the continue card doesn't refetch on every history update
        self.dgen, self.ep_rows = 0, {}  # detail-page generation counter + its episode-row widgets, for thumbnails
        self._thumbs_cache = {}  # id -> {episode: thumbnail url}, fetched from AniList once per show per session
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._style()
        self._top()
        self._body()
        self._chrome()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()  # open at a normal centered size, not fullscreen
        w, h = 1320, 800
        self.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")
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
        self.logo = ImageTk.PhotoImage(logo_image(44))
        tk.Label(bar, image=self.logo, bg=BG, bd=0).pack(side="left")
        tk.Label(bar, text="CessAnime", bg=BG, fg=FG, font=("Segoe UI Semibold", 20)).pack(side="left", padx=(10, 24))
        Pill(bar, "Bookmarks", self.show_bookmarks).pack(side="right")
        self.sd = SubDub(bar, self._schedule_prefetch)
        self.sd.pack(side="right", padx=(0, 10))
        self.continue_card = ContinueCard(bar, self.continue_watching)
        self.search_bar = SearchBar(bar, self.search)
        self.search_bar.pack(side="left", fill="x", expand=True, padx=(0, 16))
        self.search_bar.entry.focus()
        self._refresh_continue_card()

    def _body(self):
        main = tk.Frame(self, bg=BG)
        main.pack(fill="both", expand=True, padx=24, pady=(8, 20))
        self.browse = tk.Frame(main, bg=BG)
        self.heading = tk.Label(self.browse, text="", bg=BG, fg=FG, font=("Segoe UI Semibold", 17), anchor="w")
        self.heading.pack(fill="x", pady=(0, 6))
        self.grid_fc = FlowCanvas(self.browse, tile_w=W)
        self.grid_fc.pack(fill="both", expand=True)
        self.browse.pack(fill="both", expand=True)
        self.detail_host = tk.Frame(main, bg=BG)  # the show page is rebuilt fresh into here each time

    # --- browse grid ---
    def search(self):
        q = self.search_bar.get()
        self.load(lambda: anilist(q), f"Results for “{q}”" if q else "Trending now", None if q else trending_cache())

    def show_bookmarks(self):
        marked = sorted(self.marks.values(), key=lambda b: -b["ts"])
        self.load(lambda: [b["media"] for b in marked], "Your bookmarks")

    def load(self, fetch, heading, cache=None):
        """fetch() -> list of media. cache = (read, write): show the cached list at once, then refresh it in the background."""
        self._show_browse()
        self.gen += 1
        gen = self.gen
        self.heading.configure(text=heading)
        self.imgs, self.pils, self.cards, self.items = [], [], [], []
        self.grid_fc.set_tiles([])
        tk.Label(self.grid_fc.tiles, text="Loading…", bg=BG, fg=DIM, font=("Segoe UI", 12)).grid(pady=40, padx=8)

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

    def _schedule_prefetch(self):  # debounce: only look up once the user stops hovering around
        if self._pf:
            self.after_cancel(self._pf)
        self._pf = self.after(400, self._do_prefetch)

    def _do_prefetch(self):
        if self.cur:
            self._prefetch(*self.cur)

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
                p = subprocess.Popen([MPV, "--force-window=immediate", "--fullscreen", "--ytdl=no", *args], stdin=subprocess.DEVNULL,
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
        self.cur = (m, n)
        if self.status:
            self.status.configure(text="Starting…", fg=DIM)
        hh = self.hist.setdefault(str(m["id"]), {"media": m, "watched": [], "last": n, "ts": 0})
        hh["last"], hh["ts"] = n, time.time()  # remember where you are even if you stop early
        save_json(HIST_FILE, self.hist)
        self.play_ep(m, n)
        if self.open_show and self.open_show["id"] == m["id"]:
            self._refresh_tiles()
        self._refresh_continue_card()

    def continue_watching(self):
        h = max(self.hist.values(), key=lambda h: h["ts"])
        m = h["media"]
        self.open_detail(m)
        self._start_play(m, resume_ep(m, h))

    def _refresh_continue_card(self):
        if not self.hist:
            self.continue_card.pack_forget()
            return
        h = max(self.hist.values(), key=lambda h: h["ts"])
        m = h["media"]
        cached = self._cc_posters.get(m["id"])
        if cached:
            self._show_continue_card(m, h, cached)
            return

        def job():
            try:
                poster = cover(m)
            except Exception:
                poster = Image.new("RGB", (W, H), SURF2)
            self._cc_posters[m["id"]] = poster
            Q.put(("cccover", None, (m, h, poster)))
        self.pool.submit(job)

    def _on_cccover(self, data):
        self._show_continue_card(*data)

    def _show_continue_card(self, m, h, poster):
        title = m["title"]["english"] or m["title"]["romaji"]
        self.continue_card.update_card(poster, title, resume_ep(m, h))
        self.continue_card.pack(side="right", padx=(0, 10))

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
        if self.open_show and self.open_show["id"] == m["id"]:
            self._refresh_tiles()
        self._refresh_continue_card()

    def _on_err(self, msg):
        for w in self.grid_fc.tiles.winfo_children():
            w.destroy()
        tk.Label(self.grid_fc.tiles, text="Couldn't load: " + msg, bg=BG, fg=BAD, font=("Segoe UI", 11)).grid(pady=40, padx=8)

    def _on_items(self, items):
        self.items, self.pils, self.imgs = items, [None] * len(items), [None] * len(items)
        self.cards = []
        if not items:
            self.grid_fc.set_tiles([tk.Label(self.grid_fc.tiles, text="Nothing here yet", bg=BG, fg=DIM, font=("Segoe UI", 12))])
            return
        frames = []
        for i, m in enumerate(items):
            f = tk.Frame(self.grid_fc.tiles, bg=BG, cursor="hand2")
            pic = tk.Label(f, bg=BG, bd=0, width=W // 7, height=H // 15)
            pic.pack()
            h = self.hist.get(str(m["id"]))
            title = m["title"]["english"] or m["title"]["romaji"]
            tk.Label(f, text=title, bg=BG, fg=FG, wraplength=W, justify="left", anchor="nw", height=2,
                     font=("Segoe UI Semibold", 10)).pack(fill="x", pady=(8, 0))
            sub = f"Ep {h['last']}  ·  {len(h['watched'])} watched" if h else (f"{m['episodes']} episodes" if m["episodes"] else "Ongoing")
            tk.Label(f, text=sub, bg=BG, fg=ACC2 if h else DIM, anchor="w", font=("Segoe UI", 9)).pack(fill="x")
            f.pic = pic
            frames.append(f)
            self.cards.append(f)
            for w in (f, *f.winfo_children()):
                w.bind("<Button-1>", lambda e, m=m: self.open_detail(m))
                w.bind("<Enter>", lambda e, i=i: self._hover(i, True))
                w.bind("<Leave>", lambda e, i=i: self._hover(i, False))
        self.grid_fc.set_tiles(frames)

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

    # --- show page ---
    open_show = None  # the media dict currently open, or None while browsing

    def toggle_mark(self, m):
        k = str(m["id"])
        if k in self.marks:
            del self.marks[k]
        else:
            self.marks[k] = {"media": m, "ts": time.time()}
        save_json(MARK_FILE, self.marks)
        for i, it in enumerate(self.items):  # update the star on that poster if it's visible
            if it["id"] == m["id"] and i < len(self.pils) and self.pils[i]:
                self._set_poster(i)
        self.open_detail(m)  # refresh the star on the show page itself

    def open_detail(self, m):
        self.open_show = m
        h = self.hist.get(str(m["id"]))
        self.cur = (m, resume_ep(m, h))
        self._schedule_prefetch()  # start looking the resume episode up while the page renders

        self.browse.pack_forget()
        for w in self.detail_host.winfo_children():
            w.destroy()
        fc = FlowCanvas(self.detail_host, tile_w=0, gap=14, vertical=True)
        fc.pack(fill="both", expand=True)
        self.detail_host.pack(fill="both", expand=True)
        self._build_header(fc.header, m, h)
        self.update_idletasks()
        self._build_tiles(fc, m, h, self._real_count(m))

    def _real_count(self, m):
        """Cached real released-episode count for an airing show (None if AniList already gave a firm total, or we
        haven't asked ani-cli yet / the answer is stale) — kicks off a background refresh when it's missing."""
        if m["episodes"]:
            return None
        cached = self.real_eps.get(m["id"])
        if cached and time.time() - cached[0] < READY_TTL:
            return cached[1]
        self.rpool.submit(self._fetch_real_count, m)
        return cached[1] if cached else None

    def _fetch_real_count(self, m):
        try:
            n = latest_real_episode(m["title"]["romaji"], self.sd.dub)
        except Exception:
            n = None
        if n:
            self.real_eps[m["id"]] = (time.time(), n)
            Q.put(("realcount", None, m))

    def _on_realcount(self, m):
        if self.open_show and self.open_show["id"] == m["id"]:
            self._refresh_tiles()

    def _build_header(self, parent, m, h):
        title = m["title"]["english"] or m["title"]["romaji"]
        Pill(parent, "←  Back", self._show_browse, style="ghost").pack(anchor="w", pady=(0, 14))

        self.update_idletasks()
        w = max(760, parent.winfo_width() or self.winfo_width() - 48)
        idx = next((i for i, it in enumerate(self.items) if it["id"] == m["id"]), None)
        pil = self.pils[idx] if idx is not None and idx < len(self.pils) and self.pils[idx] else cover(m)
        self.hero = ImageTk.PhotoImage(hero_image(pil, m, title, w))
        tk.Label(parent, image=self.hero, bg=BG, bd=0).pack(fill="x")

        row = tk.Frame(parent, bg=BG)
        row.pack(fill="x", pady=(16, 4))
        Pill(row, f"▶  Play episode {self.cur[1]}", lambda: self._start_play(m, self.cur[1]), h=48, style="accent").pack(side="left")
        Pill(row, "★" if str(m["id"]) in self.marks else "☆", lambda: self.toggle_mark(m), w=48, h=48, style="solid").pack(side="left", padx=10)
        Pill(row, "Download", lambda: run_ani_download(self, m), h=48, style="ghost").pack(side="left")

        if h and h["watched"]:
            frac = min(1.0, len(h["watched"]) / m["episodes"]) if m["episodes"] else 0
            self.prog = ImageTk.PhotoImage(progress_image(min(w, 520), 8, frac))
            tk.Label(parent, text=f"Watched {ranges(h['watched'])}   ·   last: ep {h['last']}", bg=BG, fg=FG,
                     font=("Segoe UI Semibold", 10)).pack(anchor="w", pady=(14, 6))
            tk.Label(parent, image=self.prog, bg=BG, bd=0).pack(anchor="w")

        desc = re.sub(r"<[^>]+>|\s+", " ", m["description"] or "").strip()
        tk.Label(parent, text=textwrap.shorten(desc, 480, placeholder="…") or "No synopsis available.", bg=BG, fg=DIM,
                 wraplength=min(w, 900), justify="left", font=("Segoe UI", 10)).pack(anchor="w", pady=(14, 18))
        self.status = tk.Label(parent, text="", bg=BG, fg=DIM, wraplength=min(w, 900), justify="left", font=("Segoe UI", 9))
        self.status.pack(anchor="w", pady=(0, 10))
        tk.Label(parent, text="EPISODES", bg=BG, fg=DIM, font=("Segoe UI Semibold", 10)).pack(anchor="w", pady=(4, 10))

    def _build_tiles(self, fc, m, h, real=None):
        watched = set(h["watched"]) if h else set()
        next_ep = self.cur[1]
        self.update_idletasks()
        w = max(420, fc.winfo_width() or self.winfo_width() - 48)
        count = episode_count(m, h, real)

        self.dgen += 1
        dgen = self.dgen
        self.ep_rows = {}
        frames = []
        for n in range(1, count + 1):
            kind = "watched" if n in watched else ("next" if n == next_ep else "plain")
            img = ImageTk.PhotoImage(episode_row_image(w, n, kind, False))
            lbl = tk.Label(fc.tiles, image=img, bg=BG, bd=0, cursor="hand2")
            lbl.img, lbl.hover_img, lbl.kind, lbl.w, lbl.n, lbl.thumb = img, None, kind, w, n, None
            lbl.bind("<Button-1>", lambda e, n=n: self._start_play(m, n))
            lbl.bind("<Enter>", lambda e, lbl=lbl: self._row_hover(lbl, m, True))
            lbl.bind("<Leave>", lambda e, lbl=lbl: self._row_hover(lbl, m, False))
            frames.append(lbl)
            self.ep_rows[n] = lbl
        fc.set_tiles(frames)
        self.pool.submit(self._load_ep_thumbs, m, count, dgen)

    def _load_ep_thumbs(self, m, count, dgen):
        thumbs = self._thumbs_cache.get(m["id"])
        if thumbs is None:
            try:
                thumbs = streaming_thumbs(m["id"])
            except Exception:
                thumbs = {}
            self._thumbs_cache[m["id"]] = thumbs
        poster = None
        for n in range(1, count + 1):
            url = thumbs.get(n)
            try:
                if url:
                    img = episode_thumb(m["id"], n, url)
                else:
                    poster = poster if poster is not None else cover(m)
                    img = fallback_thumb(poster, n)
            except Exception:
                continue  # that one row just stays without a thumbnail
            Q.put(("epthumb", None, (dgen, n, img)))

    def _on_epthumb(self, data):
        dgen, n, img = data
        if dgen != self.dgen:
            return  # user moved to a different show's page meanwhile
        lbl = self.ep_rows.get(n)
        if not lbl:
            return
        lbl.thumb = img
        lbl.img = ImageTk.PhotoImage(episode_row_image(lbl.w, lbl.n, lbl.kind, False, img))
        lbl.hover_img = None  # rebuilt lazily next hover, now with the thumbnail
        lbl.configure(image=lbl.img)

    def _row_hover(self, lbl, m, on):
        if on:
            if lbl.hover_img is None:
                lbl.hover_img = ImageTk.PhotoImage(episode_row_image(lbl.w, lbl.n, lbl.kind, True, lbl.thumb))
            lbl.configure(image=lbl.hover_img)
            self._hover_ep(m, lbl.n)
        else:
            lbl.configure(image=lbl.img)

    def _hover_ep(self, m, n):
        self.cur = (m, n)
        self._schedule_prefetch()

    def _refresh_tiles(self):  # history changed while the show page is open: just reopen it
        if self.open_show:
            self.open_detail(self.open_show)

    def _show_browse(self):
        self.open_show = None
        for w in self.detail_host.winfo_children():
            w.destroy()
        self.detail_host.pack_forget()
        self.browse.pack(fill="both", expand=True)


def run_ani_download(app, m):
    run_ani(["-d", "-S", "1", "-e", str(app.cur[1]), *(["--dub"] if app.sd.dub else []), m["title"]["romaji"]])


if __name__ == "__main__":
    if not ANI:
        raise SystemExit("ani-cli not found on PATH")
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on high-DPI screens
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("JanGHub.CessAnime")  # own taskbar icon, not python's
    except Exception:
        pass
    App().mainloop()
