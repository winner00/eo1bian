#!/usr/bin/env python3
"""eo1-player on eo1-layers: native picture/video player for the EO1 where one process owns the panel.

Same contract as frame.html and player.py: polls the server's /api/frame/state?scr=1080x1920 and shows `item`,
honours `blank`, `transition` (cross-fade seconds), `poll_ms` and `remaining_ms`. The display side is
eo1-layers (debian/build/eo1-layers.c): the i.MX6 display processor's two layers with a hardware alpha
(kernel patch debian/build/kernel-ipu-alpha.py), so every switch is a cross-fade of two live sources - a video
keeps moving while it fades out, the next one already moves while it fades in - with no plane switched on or
off and no CPU copy of video frames.

  images  - decoded with Pillow, padded and rotated to the panel's raw orientation, handed over as raw BGRX
            (eo1-layers converts them to YUYV, the one format both layers keep)
  video   - the server's native variant (exactly 1920x1080 landscape H.264), VPU-decoded, looped seamlessly
  GIF     - played as its video variant

Started by player-start when eo1-layers exists and eo1.conf does not say compositor=classic (player.py with
eo1-show + eo1-video is the fallback). SIGUSR1 = poll now. Writes /run/eo1-player.json.
"""
import gzip
import http.client
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image, ImageOps

PANEL_W, PANEL_H = 1920, 1080          # raw panel (landscape)
CONF = "/etc/eo1/eo1.conf"
LAST = "/media/eo1usb/state/last.jpg"
STATUS = "/run/eo1-player.json"
CACHE_DIR = "/tmp/eo1-player"
LAYERS = "/usr/local/bin/eo1-layers"
GALLERY_ROOT = "/media/eo1gallery"              # copies made by gallery-sync.py; "active" names the one to play


UPLOADS = os.path.join(GALLERY_ROOT, "uploads")   # pictures sent from the phone (the frame's control page)
PLAYER_CMD = "/run/eo1-player-cmd"                # next / prev from the control page
PHONE_ALBUM = "Your pictures"                    # the album of the pictures uploaded from the phone
HIDDEN = os.path.join(GALLERY_ROOT, "hidden.json")  # items hidden from the phone (agent cmd=hide)
SETTINGS = os.path.join(GALLERY_ROOT, "settings.json")  # display settings from the control page (titles on/off)
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
TITLE_FONTS = "/usr/share/fonts/truetype/eo1bian/"   # open (OFL) fonts, built by debian/build/fonts.py
FONTS = {                                          # title font choices on the control page: (font, fallback)
    "sans": ("Inter-Medium.ttf", FONT),                                  # Moderne
    "eo": ("Jost-Medium.ttf", FONT),                                     # EO-stil, close to the original Brown
    "serif": ("Fraunces-Soft.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"),  # Klassisk, Souvenir-like
    "bold": ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", FONT),  # older setting, no longer offered
}
_coverage = None


def title_font(key, text):
    """The font file for the chosen title font, or its DejaVu fallback when the title has a character the font
    lacks (Cyrillic in Fraunces, for example) or the font is missing."""
    global _coverage
    name, fallback = FONTS.get(key or "sans", FONTS["sans"])
    path = os.path.join(TITLE_FONTS, name)
    if not os.path.exists(path):
        return fallback
    if _coverage is None:
        try:
            _coverage = json.load(open(TITLE_FONTS + "coverage.json"))
        except (OSError, ValueError):
            _coverage = {}
    ranges = _coverage.get(name)
    if ranges is None:
        return path
    for ch in set(text) - {" "}:
        c = ord(ch)
        if not any(a <= c <= b for a, b in ranges):
            return fallback
    return path


def display_settings():
    try:
        return json.load(open(SETTINGS, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def fill(im, view, edges="blur", focal=(0.5, 0.5)):
    """Fit a picture into the panel and handle aspect-ratio mismatch:
      - "fill"  = cover / focal-point crop (fills the entire screen with no bars)
      - "blur"  = contain + enlarged blurred/dimmed backdrop
      - "mat"   = contain + dark passe-partout mat in the picture's own colour
      - "paper" = contain + classic warm gallery-white museum paper mat with subtle bevel
      - "black" = contain + plain black bars
    A picture that already fills the panel is only scaled. Cheap on the A9: the blur is done on a tiny copy."""
    from PIL import ImageEnhance, ImageFilter, ImageStat
    w, h = view
    if edges == "fill":
        try:
            fx = max(0.0, min(1.0, float(focal[0])))
            fy = max(0.0, min(1.0, float(focal[1])))
        except (TypeError, ValueError, IndexError):
            fx, fy = 0.5, 0.5
        return ImageOps.fit(im, view, method=Image.LANCZOS, centering=(fx, fy))
    s = min(w / im.width, h / im.height)
    fw, fh = max(1, round(im.width * s)), max(1, round(im.height * s))
    if edges == "black" or (edges != "paper" and w - fw <= 4 and h - fh <= 4):
        return ImageOps.pad(im, view, color=(0, 0, 0), method=Image.BICUBIC)
    if edges == "paper":
        paper = (242, 237, 228)                                       # warm archival museum mat board
        m = 0.84                                                      # generous ~8 % gallery border
        pic = im.resize((max(1, round(fw * m)), max(1, round(fh * m))), Image.LANCZOS, reducing_gap=3.0)
        out = Image.new("RGB", view, paper)
        x, y = (w - pic.width) // 2, (h - pic.height) // 2
        # subtle 2-step bevel shadow around the mat opening
        out.paste(Image.new("RGB", (pic.width + 8, pic.height + 8), (210, 203, 192)), (x - 4, y - 4))
        out.paste(Image.new("RGB", (pic.width + 2, pic.height + 2), (146, 139, 130)), (x - 1, y - 1))
        out.paste(pic, (x, y))
        return out
    if edges == "mat":
        mean = ImageStat.Stat(im.resize((32, 32))).mean
        color = tuple(int(c * 0.22 + 14) for c in mean[:3])          # the picture's colour, very dark
        m = 0.9                                                       # 5 % mat on each side
        pic = im.resize((max(1, round(fw * m)), max(1, round(fh * m))), Image.LANCZOS, reducing_gap=3.0)
        out = Image.new("RGB", view, color)
        x, y = (w - pic.width) // 2, (h - pic.height) // 2
        edge = tuple(min(255, int(c * 1.6 + 10)) for c in color)     # a fine bevel line round the opening
        out.paste(Image.new("RGB", (pic.width + 4, pic.height + 4), edge), (x - 2, y - 2))
        out.paste(pic, (x, y))
        return out
    bg = ImageOps.fit(im, (max(1, w // 24), max(1, h // 24)), Image.BILINEAR)
    bg = bg.filter(ImageFilter.GaussianBlur(1.5)).resize(view, Image.BICUBIC)
    bg = ImageEnhance.Brightness(bg).enhance(0.45)
    pic = im.resize((fw, fh), Image.LANCZOS, reducing_gap=3.0) if (fw, fh) != im.size else im
    bg.paste(pic, ((w - fw) // 2, (h - fh) // 2))
    return bg


def caption(im, title, font_path=FONT):
    """The title centred at the bottom over a soft dark gradient (TV screensaver style, centred like a plaque), always
    on one line: the font shrinks until the title fits (down to a still readable size), and only a title too long
    even then is shortened with an ellipsis. im is the picture as the viewer sees it (portrait or landscape); drawn
    before the turn into the panel's raw orientation."""
    from PIL import ImageDraw, ImageFont
    w, h = im.size
    short = min(w, h)
    text = " ".join(title.split())
    x = max(48, w // 17)
    room = w - 2 * x
    big, small = max(24, short // 27), max(18, short // 48)   # 40 px down to 22 px in both 1080x1920 and 1920x1080
    try:
        font = ImageFont.truetype(font_path, big)
        size = big
        if font.getlength(text) > room:
            lo, hi = small, big
            best_size, best_font = small, ImageFont.truetype(font_path, small)
            while lo <= hi:
                mid = (lo + hi) // 2
                cand = ImageFont.truetype(font_path, mid)
                if cand.getlength(text) <= room:
                    best_size, best_font = mid, cand
                    lo = mid + 1
                else:
                    hi = mid - 1
            size, font = best_size, best_font
    except OSError:
        return im
    while font.getlength(text) > room and len(text) > 4:
        text = text.rstrip("…")[:-2].rstrip() + "…"
    from PIL import ImageFilter, ImageStat
    y = h - max(56, short // 18)
    band = min(h, max(180, short // 4))
    y0 = h - band
    # how bright the picture is behind the text decides how strong the gradient gets: discreet on dark pictures,
    # firm enough on white ones that white text still reads
    tw = int(font.getlength(text))
    x = (w - tw) // 2                                # centred, like a plaque under a painting
    lum = ImageStat.Stat(im.crop((x, y - size - 10, min(w, x + tw + 10), min(h, y + 12))).convert("L")).mean[0]
    peak = int(120 + 110 * max(0.0, (lum - 90) / 165))          # 120 (dark) .. 230 (white) of 255
    # composite only the bottom band in RGBA instead of converting the entire frame
    strip = im.crop((0, y0, w, h)).convert("RGBA")
    shade = Image.new("L", (1, 256))
    for yy in range(256):                              # 0 at the top of the band, peak at the bottom
        shade.putpixel((0, yy), int(peak * (yy / 255) ** 1.4))
    grad = Image.new("RGBA", (w, band), (0, 0, 0, 0))
    grad.putalpha(shade.resize((w, band)))
    strip.alpha_composite(grad, (0, 0))
    # a soft glow behind the letters (blurred dark copy), like a TV's screensaver captions
    pad = 3 * max(3, size // 7)                     # blur only the strip around the text (fast on the A9)
    sy = y - y0
    gx, gy = max(0, x - pad), max(0, sy - size - pad)
    glow = Image.new("RGBA", (min(w, x + tw + pad) - gx, min(band, sy + pad) - gy), (0, 0, 0, 0))
    ImageDraw.Draw(glow).text((x - gx, sy - gy), text, font=font, fill=(0, 0, 0, 200), anchor="ls")
    glow = glow.filter(ImageFilter.GaussianBlur(max(3, size // 7)))
    strip.alpha_composite(glow, (gx, gy))
    strip.alpha_composite(glow, (gx, gy))
    ImageDraw.Draw(strip).text((x, sy), text, font=font, fill=(255, 255, 255, 240), anchor="ls")
    out = im.copy()
    out.paste(strip.convert("RGB"), (0, y0))
    return out


def _fit_text(text, font_path, big, small, max_w):
    """Shrink font size via binary search down to `small`, then truncate with ellipsis if needed."""
    from PIL import ImageFont
    font = ImageFont.truetype(font_path, big)
    size = big
    if font.getlength(text) > max_w:
        lo, hi = small, big
        best_size, best_font = small, ImageFont.truetype(font_path, small)
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = ImageFont.truetype(font_path, mid)
            if cand.getlength(text) <= max_w:
                best_size, best_font = mid, cand
                lo = mid + 1
            else:
                hi = mid - 1
        size, font = best_size, best_font
    while font.getlength(text) > max_w and len(text) > 4:
        text = text.rstrip("…")[:-2].rstrip() + "…"
    return text, font, size


def placard(im, title, subtitle="", font_path=FONT):
    """Understated museum-wall placard in the lower-left corner: translucent dark card with hairline border,
    primary title line and optional muted subtitle (artist / year / album)."""
    from PIL import ImageDraw
    w, h = im.size
    short = min(w, h)
    t1 = " ".join((title or "").split())
    t2 = " ".join((subtitle or "").split())
    if not t1:
        return im
    margin = max(36, short // 20)
    pad_x, pad_y = max(24, short // 40), max(16, short // 60)
    max_frac = 0.48 if w > h else 0.60
    max_text_w = int(w * max_frac) - 2 * pad_x
    try:
        t1, f1, s1 = _fit_text(t1, font_path, max(22, short // 32), max(18, short // 50), max_text_w)
        f2, s2 = None, 0
        if t2:
            t2, f2, s2 = _fit_text(t2, font_path, max(16, short // 48), max(14, short // 62), max_text_w)
    except OSError:
        return im
    tw = max(int(f1.getlength(t1)), int(f2.getlength(t2)) if f2 else 0)
    gap = max(8, s1 // 4) if f2 else 0
    box_w = min(int(w * (max_frac + 0.04)), tw + 2 * pad_x + 8)
    box_h = pad_y * 2 + s1 + (gap + s2 if f2 else 0) + 6
    x0, y0 = margin, h - margin - box_h
    region = im.crop((x0, y0, x0 + box_w, y0 + box_h)).convert("RGBA")
    card_img = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(card_img)
    d.rounded_rectangle((0, 0, box_w - 1, box_h - 1), radius=10, fill=(16, 15, 14, 185),
                        outline=(255, 255, 255, 42), width=1)
    # subtle warm accent bar on the left edge, like a gallery label
    d.rounded_rectangle((10, pad_y, 13, box_h - pad_y), radius=2, fill=(240, 162, 74, 210))
    tx = pad_x + 4
    d.text((tx, pad_y + s1), t1, font=f1, fill=(246, 242, 236, 245), anchor="ls")
    if f2:
        d.text((tx, pad_y + s1 + gap + s2), t2, font=f2, fill=(186, 178, 168, 225), anchor="ls")
    region.alpha_composite(card_img, (0, 0))
    out = im.copy()
    out.paste(region.convert("RGB"), (x0, y0))
    return out


LUX_FILE = "/run/eo1-lux"
WEATHER_FILE = "/run/eo1-weather.json"
_WARM_LUT_CACHE = {}


def apply_warmth(im, amount):
    """Apply a fast LUT-based evening warm color shift (Night Shift). amount in [0..1] (0 = unchanged)."""
    amt = max(0.0, min(1.0, float(amount or 0.0)))
    if amt < 0.02:
        return im
    q = round(amt, 2)
    lut = _WARM_LUT_CACHE.get(q)
    if lut is None:
        rg, rb = 1.0 - 0.19 * q, 1.0 - 0.42 * q
        lut = (list(range(256))
               + [int(round(i * rg)) for i in range(256)]
               + [int(round(i * rb)) for i in range(256)])
        _WARM_LUT_CACHE[q] = lut
    return im.convert("RGB").point(lut)


def _hm_minutes(s, default):
    try:
        h, m = str(s).split(":", 1)
        hh, mm = int(h), int(m)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh * 60 + mm
    except (ValueError, AttributeError):
        pass
    return default


def _in_hm_window(now_min, start_s, end_s):
    a, b = _hm_minutes(start_s, 20 * 60), _hm_minutes(end_s, 7 * 60)
    if a == b:
        return False
    return (a <= now_min < b) if a < b else (now_min >= a or now_min < b)


def read_lux():
    try:
        return float(open(LUX_FILE).read().strip())
    except (OSError, ValueError):
        return None


def night_shift_amount(ds, now=None, lux=None):
    """Compute effective Night Shift warmth in [0..1] from settings.json, current time, and/or ambient lux."""
    ns = ds.get("nightShift") if isinstance(ds, dict) else None
    if not isinstance(ns, dict):
        return 0.0
    mode = ns.get("mode", "off")
    if mode not in ("schedule", "auto"):
        return 0.0
    peak = {"gentle": 0.42, "warm": 0.72, "candle": 1.0}.get(ns.get("strength", "warm"), 0.72)
    if mode == "schedule":
        lt = now if now is not None else time.localtime()
        return peak if _in_hm_window(lt.tm_hour * 60 + lt.tm_min, ns.get("start", "20:00"), ns.get("end", "07:00")) else 0.0
    lx = lux if lux is not None else read_lux()
    if lx is None:
        return 0.0
    thresh = max(2.0, min(200.0, float(ns.get("lux", 25))))
    if lx >= thresh:
        return 0.0
    low = thresh * 0.25
    frac = 1.0 if lx <= low else (thresh - lx) / max(1.0, thresh - low)
    # quantize to 0.25 steps so minor ambient sensor noise does not trigger continuous redraws
    q = round(frac * 4) / 4.0
    return round(peak * q, 2)


def read_weather_text(ds, now=None):
    """Return short cached weather string (e.g. '54° Clear') if enabled and fresh (< 4 h), else ''."""
    wx = ds.get("weather") if isinstance(ds, dict) else None
    if not isinstance(wx, dict) or not wx.get("enabled"):
        return ""
    try:
        d = json.load(open(WEATHER_FILE, encoding="utf-8"))
        ts = float(d.get("at") or 0)
        cur = now if now is not None else time.time()
        if ts and cur - ts <= 4 * 3600:
            return str(d.get("text") or "").strip()[:32]
    except (OSError, ValueError):
        pass
    return ""


def draw_clock(im, pos="top-right", fmt24=False, font_path=FONT, now=None, show_date=False, weather_text=""):
    """Minimal translucent corner clock (top-right or bottom-right) with optional date and local weather line."""
    if pos not in ("top-right", "bottom-right"):
        return im
    from PIL import ImageDraw, ImageFilter, ImageFont
    w, h = im.size
    short = min(w, h)
    lt = now if now is not None else time.localtime()
    if fmt24:
        text = "%02d:%02d" % (lt.tm_hour, lt.tm_min)
    else:
        hr = lt.tm_hour % 12 or 12
        text = "%d:%02d" % (hr, lt.tm_min)
    sub_parts = []
    if show_date:
        sub_parts.append(time.strftime("%a, %b %d", lt).replace(" 0", " "))
    if weather_text:
        sub_parts.append(weather_text.strip())
    sub = " · ".join(sub_parts)
    size = max(28, short // 24)                              # ~45 px in both portrait and landscape
    sub_size = max(16, short // 52)                          # ~21 px crisp sub-line
    try:
        font = ImageFont.truetype(font_path, size)
        sfont = ImageFont.truetype(font_path, sub_size) if sub else None
    except OSError:
        return im
    tw = int(font.getlength(text))
    sw = int(sfont.getlength(sub)) if sfont else 0
    bw = max(tw, sw)
    gap = max(8, size // 5) if sfont else 0
    total_h = size + (gap + sub_size if sfont else 0)
    margin_x = max(36, short // 22)
    margin_y = max(38, short // 24)
    pad = max(14, size // 3)
    rw, rh = bw + 2 * pad, total_h + 2 * pad + 8
    rx = max(0, w - margin_x - bw - pad)
    ry = margin_y - pad if pos == "top-right" else max(0, h - margin_y - total_h - pad - 4)
    rx2, ry2 = min(w, rx + rw), min(h, ry + rh)
    region = im.crop((rx, ry, rx2, ry2)).convert("RGBA")
    glow = Image.new("RGBA", region.size, (0, 0, 0, 0))
    tx, ty = pad + (bw - tw), pad + size
    gd = ImageDraw.Draw(glow)
    gd.text((tx, ty), text, font=font, fill=(0, 0, 0, 175), anchor="ls")
    if sfont:
        sx, sy = pad + (bw - sw), pad + size + gap + sub_size
        gd.text((sx, sy), sub, font=sfont, fill=(0, 0, 0, 175), anchor="ls")
    glow = glow.filter(ImageFilter.GaussianBlur(max(4, size // 8)))
    region.alpha_composite(glow, (0, 0))
    rd = ImageDraw.Draw(region)
    rd.text((tx, ty), text, font=font, fill=(255, 255, 255, 215), anchor="ls")
    if sfont:
        rd.text((sx, sy), sub, font=sfont, fill=(242, 236, 228, 195), anchor="ls")
    out = im.copy()
    out.paste(region.convert("RGB"), (rx, ry))
    return out


def gallery_dir():
    try:
        name = open(os.path.join(GALLERY_ROOT, "active")).read().strip()
    except OSError:
        name = "eo1-gallery"
    return os.path.join(GALLERY_ROOT, name or "eo1-gallery")


class Gallery:
    """The frame's own slideshow from the GitHub gallery: the same state the server would send (item,
    transition, remaining_ms), so apply() shows it unchanged. Items are local files (file:// URLs)."""

    def __init__(self):
        self.mtime = None
        self.dir = gallery_dir()
        self.items, self.order, self.pos, self.started = [], [], 0, 0.0
        self.settings = {}
        self._was_pinned = False

    def origin(self):
        return "the GitHub gallery" if "github" in self.dir else "the server's playlist"

    def load(self):
        self.dir = gallery_dir()
        path = os.path.join(self.dir, "manifest.json")
        upath = os.path.join(UPLOADS, "index.json")
        m = (self.dir,) + tuple(os.path.getmtime(x) if os.path.exists(x) else 0 for x in (path, upath, HIDDEN, SETTINGS))
        if m[1:3] == (0, 0):
            self.items = []
            return False
        if m != self.mtime:
            self.mtime = m
            d = {}
            try:
                d = json.load(open(path, encoding="utf-8"))
            except (OSError, ValueError):
                pass
            self.items = d.get("items", [])
            # pictures (and short videos) from the phone join the slideshow (absolute paths: outside the gallery copy)
            try:
                for e in json.load(open(upath, encoding="utf-8")):
                    is_vid = e.get("type") == "video" and os.path.exists(os.path.join(UPLOADS, e["id"] + ".mp4"))
                    it = {"id": "up-" + e["id"], "type": "video" if is_vid else "image",
                          "title": e.get("title"),
                          "artist": e.get("artist") or "",
                          "date": e.get("date") or "",
                          "album": e.get("album") or PHONE_ALBUM,
                          "fit": e.get("fit") or "auto",
                          "focal": e.get("focal"),
                          "duration": d.get("settings", {}).get("video_duration" if is_vid else "image_duration", 60),
                          "file": os.path.join(UPLOADS, e["id"] + (".mp4" if is_vid else ".jpg"))}
                    if is_vid and os.path.exists(os.path.join(UPLOADS, e["id"] + ".jpg")):
                        it["poster"] = os.path.join(UPLOADS, e["id"] + ".jpg")
                    self.items.append(it)
            except (OSError, ValueError, KeyError):
                pass
            self.settings = d.get("settings", {})
            self.mode = d.get("mode", "")
            try:
                hidden = {e["id"] for e in json.load(open(HIDDEN, encoding="utf-8"))}
            except (OSError, ValueError, KeyError):
                hidden = set()
            self.items = [it for it in self.items if "local-" + it["id"] not in hidden]
            # the albums to play: chosen on the control page (settings.json), else the gallery's default; none = all
            chosen = display_settings().get("albums")
            if chosen is None:
                chosen = self.settings.get("albums") or []
            if chosen:
                picked = [it for it in self.items if it.get("album", "") in chosen]
                if picked:
                    self.items = picked
                    self._album_miss = False
                else:
                    # the chosen album was renamed or removed: playing nothing forever helps nobody
                    if not getattr(self, "_album_miss", False):
                        self._album_miss = True
                        log("albums %s match no pictures: playing everything instead" % (chosen,))
            ids = [it["id"] for it in self.items]
            shuffle = self.shuffle()
            # a new order when the pictures changed, shuffle was switched, or non-shuffle order changed
            if set(self.order) != set(ids) or shuffle != getattr(self, "shuffled", None) \
                    or (not shuffle and self.order != ids):
                current = self.order[self.pos % len(self.order)] if self.order else None
                self.order = ids[:]
                if shuffle:
                    import random
                    random.shuffle(self.order)
                self.shuffled = shuffle
                if current in self.order:
                    if shuffle:
                        self.order.remove(current)
                        self.order.insert(0, current)
                        self.pos = 0
                    else:
                        self.pos = self.order.index(current)
                else:
                    self.pos, self.started = 0, 0.0
        return bool(self.items)

    def shuffle(self):
        """Shuffle: the control page's choice (settings.json), else the gallery's own setting (default on)."""
        v = display_settings().get("shuffle")
        return bool(self.settings.get("shuffle", True) if v is None else v)

    def state(self):
        if not self.load():
            return None
        byid = {it["id"]: it for it in self.items}
        self.order = [i for i in self.order if i in byid] or list(byid)
        now = time.monotonic()
        step = 0
        try:                                       # next / prev / show:<id> from the control page or the remote
            c = open(PLAYER_CMD).read().strip()
            step = {"next": 1, "prev": -1}.get(c, 0)
            os.remove(PLAYER_CMD)
            if c.startswith("show:") and c[5:] in self.order:
                self.pos, self.started = self.order.index(c[5:]), 0.0
        except OSError:
            pass
        if step:
            self.pos = (self.pos + step) % len(self.order)
            self.started = 0.0
        ds = display_settings()
        iv = int(ds.get("interval") or 0)          # the control page's "each picture" time
        pinned = bool(ds.get("pinned"))
        if self._was_pinned and not pinned:        # unpinned: give the current artwork a fresh interval
            self.started = now
        self._was_pinned = pinned
        keep = iv < 0 or pinned                    # "keep this picture" or pinned: stays until next/prev/unpin
        dur = lambda it: 3600 if keep else (iv or it.get("duration", 60))
        cur = byid[self.order[self.pos % len(self.order)]]
        if self.started and not keep and now - self.started >= dur(cur):
            self.pos = (self.pos + 1) % len(self.order)
            if self.pos == 0 and self.shuffle() and len(self.order) > 2:
                import random
                last = self.order[-1]
                random.shuffle(self.order)
                if self.order[0] == last:                 # never the same item twice in a row
                    self.order.append(self.order.pop(0))
            self.started = 0.0
            cur = byid[self.order[self.pos]]
        if not self.started:
            self.started = now
        f = lambda rel: "file://" + (rel if rel.startswith("/") else os.path.join(self.dir, rel))
        item = {"id": "local-" + cur["id"], "type": cur["type"], "title": cur.get("title"),
                "artist": cur.get("artist") or "", "date": cur.get("date") or "",
                "album": cur.get("album") or "",
                "fit": cur.get("fit") or "auto", "focal": cur.get("focal"), "url": f(cur["file"])}
        if cur["type"] == "video":
            item["native"] = {"url": f(cur["file"]), "rotate": 90}
            item["poster"] = f(cur["poster"]) if cur.get("poster") else None
        nxt = byid[self.order[(self.pos + 1) % len(self.order)]]
        tr = ds.get("transition")
        trans = max(0.0, min(5.0, float(tr))) if tr is not None else self.settings.get("transition", 3)
        return {"item": item, "transition": trans, "poll_ms": 5000,
                "remaining_ms": int(max(0, dur(cur) - (now - self.started)) * 1000),
                "next": {"type": nxt["type"], "url": f(nxt["file"])}, "blank": False}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def card(title, lines, qrs=(), view=(1080, 1920)):
    """A full-screen message picture (portrait 1080x1920 or landscape 1920x1080): a title, lines of text, and
    QR codes with captions, for the setup Wi-Fi, a fresh connection and an EO1 with nothing to show yet."""
    from PIL import ImageDraw, ImageFont
    if "/usr/local/lib/eo1" not in sys.path:
        sys.path.insert(0, "/usr/local/lib/eo1")
    import qrcodegen
    w, h = view
    im = Image.new("RGB", (w, h), (20, 17, 15))
    d = ImageDraw.Draw(im)
    font = lambda size: ImageFont.truetype(title_font("sans", ""), size)
    if w > h:
        # Landscape 1920x1080: title & text at top, QR code(s) laid out side-by-side below
        y = 90
        d.text((w // 2, y), title, font=font(56), fill=(243, 236, 228), anchor="ma")
        y += 96
        for ln in lines:
            color = (168, 156, 144) if ln.startswith("(") else (240, 162, 74) if ln.startswith("!") else (243, 236, 228)
            d.text((w // 2, y), ln.lstrip("!"), font=font(34), fill=color, anchor="ma")
            y += 50
        if qrs:
            y = max(y + 36, 360)
            cols = len(qrs)
            col_w = w // cols
            for idx, entry in enumerate(qrs):
                text, cap, *above = entry
                cx = col_w * idx + col_w // 2
                cy = y
                for ln in (above[0] if above else ()):
                    d.text((cx, cy), ln, font=font(32), fill=(243, 236, 228), anchor="ma")
                    cy += 46
                if above:
                    cy += 14
                q = qrcodegen.QrCode.encode_text(text, qrcodegen.QrCode.Ecc.MEDIUM)
                n = q.get_size()
                scale = min(11, 320 // (n + 8))
                side = (n + 8) * scale
                x0 = cx - side // 2
                d.rectangle((x0, cy, x0 + side, cy + side), fill=(255, 255, 255))
                for yy in range(n):
                    for xx in range(n):
                        if q.get_module(xx, yy):
                            d.rectangle((x0 + (xx + 4) * scale, cy + (yy + 4) * scale,
                                         x0 + (xx + 5) * scale - 1, cy + (yy + 5) * scale - 1), fill=(0, 0, 0))
                cy += side + 20
                if cap:
                    d.text((cx, cy), cap, font=font(28), fill=(240, 162, 74), anchor="ma")
        return im
    y = 210
    d.text((w // 2, y), title, font=font(64), fill=(243, 236, 228), anchor="ma")
    y += 130
    for ln in lines:
        f = font(40)
        color = (168, 156, 144) if ln.startswith("(") else (240, 162, 74) if ln.startswith("!") else (243, 236, 228)
        d.text((w // 2, y), ln.lstrip("!"), font=f, fill=color, anchor="ma")   # "!" = highlighted line
        y += 62
    y += 50
    for text, cap, *above in qrs:            # optional third item: lines drawn right above this QR code
        for ln in (above[0] if above else ()):
            d.text((w // 2, y), ln, font=font(40), fill=(243, 236, 228), anchor="ma")
            y += 62
        if above:
            y += 16
        q = qrcodegen.QrCode.encode_text(text, qrcodegen.QrCode.Ecc.MEDIUM)
        n = q.get_size()
        scale = min(14, 420 // (n + 8))
        side = (n + 8) * scale
        x0 = (w - side) // 2
        d.rectangle((x0, y, x0 + side, y + side), fill=(255, 255, 255))
        for yy in range(n):
            for xx in range(n):
                if q.get_module(xx, yy):
                    d.rectangle((x0 + (xx + 4) * scale, y + (yy + 4) * scale,
                                 x0 + (xx + 5) * scale - 1, y + (yy + 5) * scale - 1), fill=(0, 0, 0))
        y += side + 24
        if cap:
            d.text((w // 2, y), cap, font=font(34), fill=(240, 162, 74), anchor="ma")
            y += 50
        y += 40
    return im


_done_seen = {}


def setup_message(view=(1080, 1920)):
    """What the screen should say instead of art: ("key", picture) or None."""
    try:
        st = json.load(open("/run/eo1-install.json"))
        if st.get("error"):
            return ("install|err", card("Not installed", ["Nothing was changed on the EO1's own memory", "beyond what the log shows.",
                                                          "", "The log is in logs/ on the USB stick.", "",
                                                          st["error"][:60]], view=view))
        if st.get("done"):
            art = st.get("art")
            if art:                                # the rescued Electric Objects art: say where it is, plainly
                note = ["!Your %d Electric Objects artwork%s" % (art, "" if art == 1 else "s"), "!are saved in eo-art/ on this USB stick.",
                        "Copy them to your computer:", "this is the only copy."]
            elif art == 0:
                note = ["(no Electric Objects art was left on this EO1)"]
            else:
                note = []
            return ("install|done", card("EO1bian is installed", ["", "1. Remove the USB stick", "2. Unplug the power",
                                                                 "3. Plug the power back in", ""] + note, view=view))
        bar = "\u25a0" * st["step"] + "\u25a1" * (st["total"] - st["step"])
        return ("install|%s" % st["step"], card("Installing EO1bian", [st["text"], "", bar, "",
                                                                       "Keep the power and the stick in.",
                                                                       "(about 10 minutes)"], view=view))
    except (OSError, ValueError, KeyError):
        pass
    try:
        st = json.load(open("/run/eo1-setup-ap.json"))
        lines = ["!First turn off mobile data on your phone"]
        if st.get("message"):
            lines = [st["message"], ""] + lines
        return ("setup|%s|%s" % (st["ssid"], st.get("message")),
                card("Set up this EO1", lines,
                     [("WIFI:T:WPA;S:%s;P:%s;;" % (st["ssid"], st["code"]), "",
                       ["1. Join the Wi-Fi " + st["ssid"], "password " + st["code"]]),
                      (st["url"] + "#token=" + conf().get("token", "eo1"), "",
                       ["2. Open the setup page", st["url"].replace("http://", "")])], view=view))
    except (OSError, ValueError, KeyError):
        pass
    try:
        st = json.load(open("/run/eo1-setup-done.json"))
        at = st["at"]
        seen = _done_seen.setdefault(at, time.monotonic())
        if len(_done_seen) > 8:
            _done_seen.clear()
            _done_seen[at] = seen
        timeout = float(st.get("timeout", 30))
        if not st.get("dismissed") and time.monotonic() - seen < timeout:
            head = ["to " + st["ssid"], ""] if st.get("ssid") and not st.get("title") else []
            return ("done|%s" % at, card(st.get("title") or "Connected",
                                         head + ["Open on your phone:" if st.get("title") else "Control this EO1 at",
                                                 st["url"].replace("http://", "")]
                                         + ([] if st.get("title") else ["", "(mobile data can go back on now)"]),
                                         [(st["url"] + "#token=" + conf().get("token", "eo1"),
                                           "scan to open the control page")], view=view))
        if not st.get("title") and not st.get("welcomeDone"):
            # after the first setup: the plain EO1bian picture until the owner does something on the control page
            # (agent end_welcome), also when there are pictures already (no QR code: the phone is there by now)
            return ("welcome|%s" % at, welcome("", view=view))
    except (OSError, ValueError, KeyError):
        pass
    return None


LOGO = "/usr/share/eo1/eo1bian-main.png"          # the EO1bian picture shown before there are any of yours


def welcome(ip, view=(1080, 1920)):
    """Nothing to show yet (no gallery, no server): the EO1bian picture, and at the bottom how to add pictures
    (the control page's address and QR code on a soft dark band). Falls back to a plain card without the file."""
    url = "http://%s:2324/" % ip if ip else None
    try:
        im = fill(Image.open(LOGO).convert("RGB"), view, edges="blur")
    except OSError:
        lines = ["Nothing to show yet.", "", "Add pictures from your phone", "on the EO1's control page."]
        return card("EO1 is ready", lines + ([""] + [url.replace("http://", "")] if url else []),
                    [(url + "#token=" + conf().get("token", "eo1"), "scan to open the control page")] if url else [],
                    view=view)
    if not url:
        return im
    from PIL import ImageDraw, ImageFont
    if "/usr/local/lib/eo1" not in sys.path:
        sys.path.insert(0, "/usr/local/lib/eo1")
    import qrcodegen
    w, h = im.size
    band_h = min(h, 460 if w > h else 560)
    band = Image.new("L", (1, 256))
    for yy in range(256):                                  # transparent at the top, ~80 % black at the bottom
        band.putpixel((0, yy), int(205 * (yy / 255) ** 1.3))
    shade = Image.new("RGBA", (w, band_h), (0, 0, 0, 0))
    shade.putalpha(band.resize((w, band_h)))
    im = im.convert("RGBA")
    im.alpha_composite(shade, (0, h - band_h))
    im = im.convert("RGB")
    d = ImageDraw.Draw(im)
    font = lambda size: ImageFont.truetype(title_font("sans", ""), size)
    q = qrcodegen.QrCode.encode_text(url + "#token=" + conf().get("token", "eo1"), qrcodegen.QrCode.Ecc.MEDIUM)
    n = q.get_size()
    scale = (210 if w > h else 230) // (n + 6)
    side = (n + 6) * scale
    x0 = (w - side) // 2
    y0 = h - side - 96
    d.rounded_rectangle((x0, y0, x0 + side, y0 + side), radius=14, fill=(255, 255, 255))
    for yy in range(n):
        for xx in range(n):
            if q.get_module(xx, yy):
                d.rectangle((x0 + (xx + 3) * scale, y0 + (yy + 3) * scale,
                             x0 + (xx + 4) * scale - 1, y0 + (yy + 4) * scale - 1), fill=(0, 0, 0))
    d.text((w // 2, y0 - 30), "Add pictures from your phone", font=font(34), fill=(236, 232, 245), anchor="ms")
    d.text((w // 2, y0 + side + 48), url.replace("http://", "").rstrip("/"), font=font(28), fill=(168, 164, 186), anchor="ms")
    return im


def screen_off():
    """The screen is off (the agent's screenOff: backlight off, or dimmed to the lowest level in dim mode)."""
    if os.path.exists("/run/eo1-dimmed"):
        return True
    try:
        for b in os.listdir("/sys/class/backlight"):
            return open(os.path.join("/sys/class/backlight", b, "bl_power")).read().strip() != "0"
    except OSError:
        pass
    return False


def notify(msg):
    """sd_notify without the systemd module (WatchdogSec= in eo1-player.service)."""
    sock = os.environ.get("NOTIFY_SOCKET")
    if not sock:
        return
    import socket
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        s.connect("\0" + sock[1:] if sock.startswith("@") else sock)
        s.send(msg.encode())
        s.close()
    except OSError:
        pass


_fb_lock = threading.Lock()


def fb_write(im):
    """The picture on screen also into fb0 (imx-drm's fbdev, RGB565), in the background: fb0 is what the panel
    shows for a moment whenever eo1-layers is restarted (player restart, watchdog). Without this it showed
    whatever an older player had left there (seen: an old Flower Power poster flashing up)."""
    def run():
        try:
            data = im.convert("BGR;16").tobytes()
            with _fb_lock:
                with open("/dev/fb0", "r+b") as f:
                    f.write(data)
        except Exception:  # noqa: BLE001 - cosmetic
            pass
    threading.Thread(target=run, daemon=True).start()


def uptime():
    try:
        return float(open("/proc/uptime").read().split()[0])
    except (OSError, ValueError):
        return 0.0


def conf():
    c = {"server": "", "rotate": "270"}
    try:
        for line in open(CONF, encoding="utf-8"):
            if "=" in line:
                k, v = line.strip().split("=", 1)
                c[k.strip()] = v.strip()
    except OSError:
        pass
    return c


class Panel:
    """eo1-layers owns the display. Commands on its stdin: "image <file.raw> <fade_ms>" and
    "video <file.mp4> <fade_ms>"; it answers "ok <ms>" once the new source is fully up, "error <text>" when it
    could not be shown (the previous source stays)."""

    def __init__(self, rotate):
        self.rotate = int(rotate or 0) % 360
        self.proc = None
        self.current = None              # what is on screen: ("image", PIL image) or ("video", path)
        self.n = 0
        self.lock = threading.Lock()

    def effective_rotate(self):
        v = display_settings().get("rotate")
        if v in (0, 90, 180, 270):
            return int(v)
        return self.rotate

    def view_size(self):
        r = self.effective_rotate()
        return (PANEL_H, PANEL_W) if r in (90, 270) else (PANEL_W, PANEL_H)

    def to_panel(self, im, title=None, font=FONT, edges="black", subtitle="", title_style="caption",
                 clock="off", clock24h=False, clock_font=None, focal=(0.5, 0.5),
                 clock_date=False, weather_text="", warmth=0.0):
        """A picture as the viewer sees it (framed per edges, optional title/placard, corner clock/date/weather,
        and Night Shift warm tint) -> raw panel frame orientation."""
        r = self.effective_rotate()
        view = (PANEL_H, PANEL_W) if r in (90, 270) else (PANEL_W, PANEL_H)
        im = fill(im.convert("RGB"), view, edges, focal=focal)
        if title:
            if title_style == "placard":
                im = placard(im, title, subtitle, font)
            else:
                im = caption(im, title, font)
        if clock in ("top-right", "bottom-right"):
            im = draw_clock(im, clock, clock24h, clock_font or font, show_date=clock_date, weather_text=weather_text)
        if warmth:
            im = apply_warmth(im, warmth)
        return im.rotate((360 - r) % 360, expand=True) if r else im

    def _raw(self, im):
        self.n += 1
        path = os.path.join(CACHE_DIR, "frame%d.raw" % (self.n % 2))
        with open(path, "wb") as f:
            f.write(im.tobytes("raw", "BGRX"))
        return path

    def _readline_timeout(self, timeout):
        out = []
        t = threading.Thread(target=lambda: out.append(self.proc.stdout.readline()), daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            return None
        return (out[0] if out else "").strip()

    def start(self):
        if self.proc and self.proc.poll() is None:
            return
        self.proc = subprocess.Popen([LAYERS], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        line = self._readline_timeout(15)
        if line is None:
            log("eo1-layers did not start in 15 s: killing it")
            self.stop()
            return
        log("eo1-layers:", line or "did not start")
        if self.current is not None:     # restarted: put back what was on screen, no fade
            kind, what = self.current
            self._cmd("%s %s 0" % (kind, self._raw(what) if kind == "image" else what))

    def stop(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.write("quit\n")
                self.proc.stdin.flush()
                self.proc.wait(5)
            except Exception:  # noqa: BLE001
                self.proc.kill()
                try:
                    self.proc.wait(5)
                except Exception:  # noqa: BLE001
                    pass
        elif self.proc:
            try:
                self.proc.wait(1)
            except Exception:  # noqa: BLE001
                pass
        self.proc = None

    def _cmd(self, line, timeout=60):
        """one command, one reply - with a timeout, so a hung eo1-layers cannot hang the player"""
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        reply = self._readline_timeout(timeout)
        if reply is None:
            log("eo1-layers did not answer in %d s: restarting it" % timeout)
            self.stop()
            return ""
        return reply

    def _send(self, kind, what, arg, fade_s):
        with self.lock:
            self.start()
            if not self.proc:
                return False
            if kind == "image":
                arg = self._raw(what)
            fade_ms = int(fade_s * 1000) if self.current is not None else 0
            try:
                reply = self._cmd("%s %s %d" % (kind, arg, fade_ms))
            except Exception as e:  # noqa: BLE001 - it died: restart at the next show
                log("eo1-layers failed:", e)
                self.stop()
                return False
            if not reply.startswith("ok"):
                log("eo1-layers:", reply or "no reply")
                if not reply:
                    self.stop()
                return False
            if fade_ms:
                log("fade %s:" % kind, reply)
            self.current = (kind, what)
            return True

    def show(self, im, fade_s):
        """Cross-fade from what is on screen to a picture (already in panel orientation)."""
        if self._send("image", im, None, fade_s):
            fb_write(im)
            return True
        return False

    def video(self, path, fade_s):
        """Cross-fade from what is on screen to a looping video."""
        return self._send("video", path, path, fade_s)


def resolve_edges(ds, item=None):
    """Resolve effective framing mode ("fill", "blur", "mat", "paper", "black") from global settings + per-item fit."""
    global_edges = ds.get("edges", "blur")
    if global_edges not in ("blur", "mat", "paper", "black", "fill"):
        global_edges = "blur"
    fit = "auto"
    if item:
        fit = item.get("fit") or "auto"
        if fit == "auto":
            fit = (ds.get("itemFit") or {}).get(item.get("id", ""), "auto")
    if fit == "cover":
        return "fill"
    if fit == "contain":
        return global_edges if global_edges != "fill" else "blur"
    return global_edges


def resolve_focal(ds, item=None):
    """Resolve per-item normalized focal point (fx, fy) in [0..1] for Fill cropping."""
    raw = None
    if item:
        raw = item.get("focal")
        if raw is None:
            raw = (ds.get("itemFocal") or {}).get(item.get("id", ""))
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            fx = max(0.0, min(1.0, float(raw[0])))
            fy = max(0.0, min(1.0, float(raw[1])))
            return (fx, fy)
        except (TypeError, ValueError):
            pass
    return (0.5, 0.5)


class Player:
    def __init__(self):
        c = conf()
        self.base = c["server"].split("/frame")[0]
        self.panel = Panel(c.get("rotate", "270"))
        self.key = None
        self._base_key = None              # item key without clock minute, to skip cross-fade on minute ticks
        self.paused = None                 # monotonic time the screen went off: slideshow waits until on again
        self.stopping = False
        self.last_status = {}
        self.wake = threading.Event()
        self.black = Image.new("RGB", (PANEL_W, PANEL_H))
        self.pre = {}                     # url -> bytes of the next picture, fetched while the current one shows
        self.pre_busy = None
        self.pre_lock = threading.Lock()
        self._cur_img = None              # (url, bytes) of the active HTTP image: avoids re-downloading on clock/settings redraws
        self._http_lock = threading.Lock()
        self._http_pool = {}              # (scheme, host, port) -> [(HTTPConnection, last_used_monotonic), ...]
        self.video_busy = None            # native URL of a video being prefetched
        self.video_lock = threading.Lock()
        signal.signal(signal.SIGUSR1, lambda *_: self.wake.set())
        signal.signal(signal.SIGTERM, self._quit)
        os.makedirs(CACHE_DIR, exist_ok=True)

    def _quit(self, *_):
        self.stopping = True
        self.wake.set()

    def _http_borrow(self, key, timeout):
        lock = getattr(self, "_http_lock", None)
        if lock is None:
            lock = self._http_lock = threading.Lock()
            self._http_pool = {}
        now = time.monotonic()
        with lock:
            bucket = self._http_pool.get(key)
            while bucket:
                conn, ts = bucket.pop()
                if now - ts < 55.0 and conn.sock is not None:
                    conn.timeout = timeout
                    try:
                        conn.sock.settimeout(timeout)
                        return conn, True
                    except OSError:
                        pass
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        scheme, host, port = key
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        return cls(host, port, timeout=timeout), False

    def _http_return(self, key, conn):
        lock = getattr(self, "_http_lock", None)
        if lock is None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            return
        now = time.monotonic()
        with lock:
            bucket = self._http_pool.setdefault(key, [])
            if len(bucket) < 2 and conn.sock is not None:
                bucket.append((conn, now))
                return
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    def _close_http(self):
        lock = getattr(self, "_http_lock", None)
        if lock is None:
            return
        with lock:
            for bucket in self._http_pool.values():
                for conn, _ in bucket:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
            self._http_pool.clear()

    def get(self, url, timeout=10, accept_gzip=None):
        cur_url = url
        for _ in range(5):
            parsed = urllib.parse.urlsplit(cur_url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
                with urllib.request.urlopen(cur_url, timeout=timeout) as r:
                    return r.read()
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            key = (parsed.scheme, parsed.hostname, port)
            target = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
            use_gzip = ("/api/frame/" in (parsed.path or "")) if accept_gzip is None else bool(accept_gzip)
            headers = {"User-Agent": "eo1bian"}
            if use_gzip:
                headers["Accept-Encoding"] = "gzip"
            last_err = None
            for _attempt in range(2):
                conn, reused = self._http_borrow(key, timeout)
                try:
                    conn.putrequest("GET", target, skip_accept_encoding=True)
                    for hk, hv in headers.items():
                        conn.putheader(hk, hv)
                    conn.endheaders()
                    resp = conn.getresponse()
                    data = resp.read()
                    status = resp.status
                    reason = resp.reason
                    resp_headers = resp.headers
                    keep = not resp.will_close and conn.sock is not None
                except (http.client.HTTPException, OSError) as e:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
                    last_err = e
                    if reused:
                        continue
                    raise
                if keep:
                    self._http_return(key, conn)
                else:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
                if status in (301, 302, 303, 307, 308):
                    loc = resp_headers.get("Location")
                    if loc:
                        cur_url = urllib.parse.urljoin(cur_url, loc)
                        break
                if status >= 400:
                    raise urllib.error.HTTPError(cur_url, status, reason, resp_headers, None)
                ce = (resp_headers.get("Content-Encoding") or "").lower()
                if "gzip" in ce and data:
                    data = gzip.decompress(data)
                return data
            else:
                if last_err is not None:
                    raise last_err
        raise urllib.error.URLError("too many redirects")

    def fetch(self, url):
        if url.startswith("file://"):            # the GitHub gallery on the frame's own storage
            self._cur_img = None
            with open(url[7:], "rb") as f:
                return f.read()
        cur = getattr(self, "_cur_img", None)
        if cur is not None and cur[0] == url:
            return cur[1]
        lock = getattr(self, "pre_lock", None)
        if lock is not None:
            with lock:
                data = self.pre.pop(url, None)
        else:
            data = getattr(self, "pre", {}).pop(url, None)
        if data is None:
            data = self.get(self.base + url)
        self._cur_img = (url, data)
        return data

    def prefetch(self, item):
        """Download the next item in the background, so the switch at the end of the current one starts at
        once: a 2 MB exact-size JPEG takes 1-5 s over the EO1's Wi-Fi, a 25 MB video ~20 s. Videos go to the RAM
        cache (/tmp, tmpfs) like any video, never to the eMMC."""
        if not item or str(item.get("url", "")).startswith("file://"):
            return                               # gallery items are local already
        native = (item.get("native") or {}).get("url")
        if item.get("type") in ("video", "gif") and native:
            if self.video_busy or os.path.exists(os.path.join(CACHE_DIR, os.path.basename(native))):
                return
            self.video_busy = native
            threading.Thread(target=self._prefetch_video, args=(native,), daemon=True).start()
            return
        if item.get("type") not in (None, "image") or not item.get("url"):
            return
        url = item["url"]
        cur = getattr(self, "_cur_img", None)
        if cur is not None and cur[0] == url:
            return
        with self.pre_lock:
            if url in self.pre or url == self.pre_busy:
                return
            self.pre_busy = url

        def run():
            try:
                data = self.get(self.base + url, timeout=60)
                with self.pre_lock:
                    self.pre = {url: data}    # only the next one
            except Exception:  # noqa: BLE001 - it is fetched again when it is due
                pass
            finally:
                self.pre_busy = None
        threading.Thread(target=run, daemon=True).start()

    def _prefetch_video(self, url):
        try:
            self.video_file(url, keep_current=True)
            log("next video ready:", os.path.basename(url))
        except Exception as e:  # noqa: BLE001 - fetched again when it is due
            log("video prefetch failed:", e)
        finally:
            self.video_busy = None

    def status(self, **kw):
        self.last_status = kw
        try:
            with open(STATUS + ".tmp", "w") as f:
                json.dump(dict(kw, at=time.time(), paused=bool(getattr(self, "paused", None))), f)
            os.replace(STATUS + ".tmp", STATUS)
        except OSError:
            pass

    def image(self, data, title=None, item=None):
        ds = display_settings()
        edges = resolve_edges(ds, item)
        focal = resolve_focal(ds, item)
        src = Image.open(io.BytesIO(data))
        src.draft("RGB", (PANEL_W, PANEL_W))   # keep up to 1920px in both portrait and landscape (and Fill crop)
        src = ImageOps.exif_transpose(src) or src
        if not ds.get("titles"):
            title = None
        subtitle = ""
        if title and item:
            artist = (item.get("artist") or "").strip()
            date = (item.get("date") or "").strip()
            if artist and date and date not in artist:
                subtitle = "%s · %s" % (artist, date)
            else:
                subtitle = artist or date
            if not subtitle:
                alb = (item.get("album") or "").strip()
                if alb and alb != PHONE_ALBUM:
                    subtitle = alb
        font_key = ds.get("font")
        weather_text = read_weather_text(ds)
        warmth = night_shift_amount(ds)
        tfont = title_font(font_key, (title or "") + subtitle)
        cfont = title_font(font_key, "0123456789:,- " + weather_text)
        return self.panel.to_panel(
            src,
            title=title,
            font=tfont,
            edges=edges,
            subtitle=subtitle,
            title_style=ds.get("titleStyle", "caption"),
            clock=ds.get("clock", "off"),
            clock24h=bool(ds.get("clock24h")),
            clock_font=cfont,
            focal=focal,
            clock_date=bool(ds.get("clockDate")),
            weather_text=weather_text,
            warmth=warmth,
        )

    def video_file(self, url, keep_current=True):
        """The video in the RAM cache, downloaded if needed (one download at a time: a prefetch of the same
        file is waited for). The cache keeps the video playing plus the new one (two ~5-25 MB files in a 128 MB
        tmpfs)."""
        if url.startswith("file://"):            # gallery videos play straight from the frame's storage
            return url[7:]
        path = os.path.join(CACHE_DIR, os.path.basename(url))
        with self.video_lock:
            if os.path.exists(path):
                return path
            cur = self.panel.current
            for f in os.listdir(CACHE_DIR):
                full = os.path.join(CACHE_DIR, f)
                if f.endswith((".mp4", ".part")) and not (keep_current and cur and cur[0] == "video" and cur[1] == full):
                    try:
                        os.unlink(full)
                    except OSError:
                        pass
            import shutil
            tmp = path + ".part"
            try:
                with urllib.request.urlopen(self.base + url, timeout=120) as r, open(tmp, "wb") as f:
                    shutil.copyfileobj(r, f, 65536)
                os.replace(tmp, path)
            except Exception:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
            return path

    def apply(self, st):
        item = st.get("item") or {}
        ds = display_settings()
        tr = ds.get("transition")
        fade = max(0.0, min(5.0, float(tr))) if tr is not None else float(st.get("transition") or 0)
        if st.get("blank"):
            if self.key != "blank":
                self.panel.show(self.black, min(fade, 1.0))
                self.key = "blank"
                self._base_key = None
                self._cur_img = None
                self.status(showing="blank")
            return
        if not item:
            return
        native = (item.get("native") or {}).get("url")
        typ = item.get("type")
        is_video = typ in ("video", "gif") and bool(native)
        rot = self.panel.effective_rotate()
        base_key = "%s|%s|%s" % (item.get("id"), item.get("url"), native)
        clk_pos = ds.get("clock", "off")
        warmth = 0.0 if is_video else night_shift_amount(ds)
        if not is_video and clk_pos in ("top-right", "bottom-right"):
            wx = read_weather_text(ds)
            dstr = time.strftime("%Y-%m-%d") if ds.get("clockDate") else ""
            key = "%s|r:%d|clk:%s|d:%s|w:%s|ns:%.2f" % (base_key, rot, time.strftime("%H:%M"), dstr, wx, warmth)
        else:
            key = "%s|r:%d|ns:%.2f" % (base_key, rot, warmth)
        if key == self.key:
            return
        # Same artwork redrawn only because the clock ticked, rotation changed, or display settings refreshed
        if not is_video and base_key == self._base_key:
            fade = 0.0
        try:
            showing = typ or "image"
            if is_video:
                log("video", item.get("id"), native)
                ok = self.panel.video(self.video_file(native), fade)
                if ok and item.get("poster"):        # its first frame into fb0 (see fb_write)
                    try:
                        fb_write(self.image(self.fetch(item["poster"]), item=item))
                    except Exception:  # noqa: BLE001
                        pass
                if not ok:
                    poster = item.get("poster")
                    log("video does not play, showing its poster", poster)
                    if not poster or not self.panel.show(self.image(self.fetch(poster), item.get("title"), item=item), fade):
                        return
                    showing = "poster"
            else:
                if typ in (None, "image"):
                    url = item.get("url")
                elif item.get("poster"):
                    url = item["poster"]
                else:
                    self.key = key       # not transcoded yet: tried again once the variant exists (key changes)
                    log("item", item.get("id"), "has no EO1 variant or poster yet")
                    return
                if base_key != self._base_key:
                    log("image", item.get("id"), url)
                if not self.panel.show(self.image(self.fetch(url), item.get("title"), item=item), fade):
                    return
            self.key = key
            self._base_key = base_key
            self.status(showing=showing, id=item.get("id"), url=item.get("url"), title=item.get("title"))
        except Exception as e:  # noqa: BLE001 - keep showing what is up, retry at the next poll
            log("could not show item", item.get("id"), e)

    def _poll_state(self, source, fails, gallery, last_probe):
        """Return (state, new_fails, new_last_probe). In source=auto, fall back to local gallery after 3 failures
        and probe the LAN server every 60 s to seamlessly resume once it comes back."""
        vw, vh = self.panel.view_size() if getattr(self, "panel", None) else (PANEL_H, PANEL_W)
        scr = "%dx%d" % (vw, vh)
        if source == "github":
            st = gallery.state()
            if st is None:
                raise RuntimeError("no gallery on the frame yet")
            return st, fails, last_probe
        if source == "auto" and fails >= 3 and gallery.load():
            now = time.monotonic()
            if now - last_probe >= 60.0:
                last_probe = now
                try:
                    st = json.loads(self.get(self.base + "/api/frame/state?scr=" + scr, timeout=5))
                    log("server is back")
                    return st, 0, last_probe
                except Exception:  # noqa: BLE001 - still offline: stay on the local gallery
                    pass
            st = gallery.state()
            if st is None:
                raise RuntimeError("no gallery on the frame yet")
            return st, fails, last_probe
        st = json.loads(self.get(self.base + "/api/frame/state?scr=" + scr, timeout=8))
        return st, 0, last_probe

    def run(self):
        try:
            try:
                with open(LAST, "rb") as f:
                    self.panel.show(self.panel.to_panel(Image.open(io.BytesIO(f.read()))), 0)
                log("last picture shown")
            except Exception as e:  # noqa: BLE001
                log("no last picture:", e)
                self.panel.show(self.black, 0)
            fails = 0
            last_probe = 0.0
            gallery = Gallery()
            source = conf().get("source", "auto")
            if not conf().get("server"):               # no server: the EO1's own gallery and uploads only
                source = "github"
            while not self.stopping:
                self.wake.clear()
                delay = 10.0
                view = self.panel.view_size()
                msg = setup_message(view=view)         # the setup Wi-Fi or a fresh connection: say so on the screen
                if msg:
                    mkey = "%s|r:%d" % (msg[0], self.panel.effective_rotate())
                    if self.key != mkey:
                        self.panel.show(self.panel.to_panel(msg[1]), 1.0)
                        self.key = mkey
                        self._base_key = None
                        self.status(showing="setup")
                    notify("WATCHDOG=1")
                    self.wake.wait(5)
                    continue
                if self.key and self.key.startswith(("setup|", "done|")):   # "welcome|" stays until there is art
                    self.key = None                    # back to the art
                    self._base_key = None
                if screen_off():                       # paused while the screen is off (the agent wakes us on a change)
                    if not self.paused:
                        self.paused = time.monotonic()
                        if (self.panel.current or ("",))[0] == "video":
                            self.panel.show(self.black, 0)   # no video decoding in the dark; it restarts when on
                            self.key = None
                            self._base_key = None
                        self.status(**self.last_status)
                        log("screen off: slideshow paused")
                    notify("WATCHDOG=1")
                    self.wake.wait(30)
                    continue
                if self.paused:                        # on again: the picture keeps the time it had left
                    if gallery.started:
                        gallery.started += time.monotonic() - self.paused
                    self.paused = None
                    self.status(**self.last_status)
                    log("screen on: slideshow resumed")
                try:                                   # "refresh" (display settings changed): show the item again
                    if open(PLAYER_CMD).read().strip() == "refresh":
                        os.remove(PLAYER_CMD)
                        self.key = None
                except OSError:
                    pass
                try:
                    st, fails, last_probe = self._poll_state(source, fails, gallery, last_probe)
                    self.apply(st)
                    self.prefetch(st.get("next"))
                    delay = max(2.0, (st.get("poll_ms") or 10000) / 1000.0)
                    rem = st.get("remaining_ms")
                    if rem is not None and rem + 300 < delay * 1000:
                        delay = max(1.0, (rem + 300) / 1000.0)
                    if display_settings().get("clock", "off") in ("top-right", "bottom-right"):
                        to_min = max(1.0, 60.25 - (time.time() % 60))
                        if to_min < delay:
                            delay = to_min
                except Exception as e:  # noqa: BLE001 - server/Wi-Fi not there yet: keep the picture, retry
                    fails += 1
                    if fails == 3 and source == "auto" and gallery.load():
                        last_probe = time.monotonic()
                        log("server not reachable: playing the copy on the frame (%s)" % gallery.origin())
                    delay = 1.0 if uptime() < 90 or (fails >= 3 and gallery.items) else min(30.0, 2.0 * fails)
                    if fails in (1, 5) or fails % 30 == 0:
                        log("server not reachable:", e)
                    wkey = "welcome|r:%d" % self.panel.effective_rotate()
                    if fails >= 6 and not gallery.items and uptime() > 60 and self.key != wkey:
                        try:                           # nothing at all to show: how to get started
                            ip = subprocess.run(["sh", "-c", "ip -4 -o addr show wlan0 | sed -n 's/.*inet \\([0-9.]*\\).*/\\1/p'"],
                                                capture_output=True, text=True, timeout=5).stdout.strip()
                            self.panel.show(self.panel.to_panel(welcome(ip, view=view)), 1.0)
                            self.key = wkey
                            self.status(showing="welcome")
                        except Exception as e2:  # noqa: BLE001
                            log("welcome card:", e2)
                notify("WATCHDOG=1")
                self.wake.wait(delay)
        finally:
            self._close_http()
            self.panel.stop()


if __name__ == "__main__":
    with open("/run/eo1-player.pid", "w") as f:
        f.write(str(os.getpid()))
    Player().run()
