#!/usr/bin/env python3
"""eo1-agent: the EO1's HTTP API on port 2324 - the control page, the setup page, the live remote and scripts all
use it: GET /?cmd=<cmd>&token=<token>[&value=|&url=|...], JSON replies {"status": "OK"|"Error", "statustext": ...}.

Runs as root (backlight sysfs, nmcli). In the optional browser mode it talks to Chromium through its DevTools port
on 127.0.0.1:9222 (poll / reload / load URL) and takes screenshots with grim inside the cage session of user eo1.
Config: /etc/eo1/eo1.conf (written by eo1-config from eo1.txt on the stick).
"""
import collections
import glob
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys_path = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else "/usr/local/lib/eo1"
import sys
sys.path.insert(0, sys_path)
import ntfyremote  # live remote from anywhere through ntfy (encrypted, a fixed list of commands)
import pairing  # connect a computer: one-time code + one command (SSH key, "ssh eo1")
import wifi as eo1wifi  # wpa_supplicant/networkd mode (default); nmcli mode when /run/eo1-nm-on exists

try:
    VERSION = open("/etc/eo1bian-version").read().strip()     # set by the image build and by updates
except OSError:
    VERSION = "debian-0.1"
PORT = 2324
CONF = "/etc/eo1/eo1.conf"
STICK = "/media/eo1usb"
DEVTOOLS = "http://127.0.0.1:9222"
KIOSK_USER = "eo1"
STATE = {"brightness": None, "last_poll_cmd": 0}
SCREEN_LOCK = threading.Lock()
WANTED = "/run/eo1-brightness"   # the brightness asked for (0-255), before the night cap
SPLASH_NOW = threading.Event()   # set when the screen goes off: save the picture for the next boot at once


def conf():
    c = {"server": "", "token": "eo1", "rotate": "90"}
    try:
        for line in open(CONF, encoding="utf-8"):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                c[k.strip().lower()] = v.strip().strip('"')
    except OSError:
        pass
    return c


def sh(cmd, timeout=15):
    try:
        r = subprocess.run(cmd if isinstance(cmd, list) else shlex.split(cmd), capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except Exception as e:  # noqa
        return 1, "", str(e)


# ------------------------------------------------------------------ backlight
def backlights():
    base = "/sys/class/backlight"
    try:
        return [os.path.join(base, d) for d in sorted(os.listdir(base))]
    except OSError:
        return []


def _write(path, value):
    try:
        with open(path, "w") as f:
            f.write(str(value))
        return True
    except OSError:
        return False


def night_cap():
    """Highest allowed brightness (0-255) right now: night_max % (default 80) inside night= (default
    19:00-07:00, may wrap midnight), 255 otherwise. Applies to every setter, auto brightness included."""
    c = conf()
    try:
        a, b = c.get("night", "19:00-07:00").split("-")
        lo, hi = (int(x.split(":")[0]) * 60 + int(x.split(":")[1]) for x in (a, b))
        pct = max(1, min(100, int(c.get("night_max", "80"))))
    except (ValueError, IndexError):
        return 255
    t = time.localtime()
    now = t.tm_hour * 60 + t.tm_min
    inside = lo <= now < hi if lo < hi else (now >= lo or now < hi)
    # pct is perceived brightness: the eye is far from linear, 80 % PWM looked like ~93 % ("far too bright at
    # night"). Gamma 2.2: 80 % -> 156/255, 50 % -> 56/255.
    return max(1, round(255 * (pct / 100) ** 2.2)) if inside else 255


def set_brightness(v255):
    """0-255 like the Android app; scaled to each backlight's max_brightness (256 linear levels with the EO1
    dtb since 3 Nov 2026), capped by night_cap(). STATE["brightness"] keeps the wanted value, so the cap lifts
    by itself in the morning."""
    v255 = max(0, min(255, int(v255)))
    if v255 > 0:
        STATE["brightness"] = v255
        try:
            with open(WANTED, "w") as f:
                f.write(str(v255))
        except OSError:
            pass
    return write_level(v255)


def write_level(v255):
    """Put a 0-255 level on the backlights (night cap applied), without touching the wanted manual level."""
    v255 = min(max(0, int(v255)), night_cap())
    done = []
    for b in backlights():
        try:
            mx = int(open(os.path.join(b, "max_brightness")).read().strip() or "1")
        except (OSError, ValueError):
            mx = 255
        val = round(v255 * mx / 255)
        if v255 > 0 and val == 0:
            val = 1
        if _write(os.path.join(b, "brightness"), val):
            done.append(f"{os.path.basename(b)}={val}/{mx}")
    return done


# ------------------------------------------------------------------ settings kept on the EO1 (gallery partition)
SETTINGS = "/media/eo1gallery/settings.json"     # titles, font, auto-brightness range, schedule, interval


def load_settings():
    try:
        return json.load(open(SETTINGS, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(cur):
    with open(SETTINGS + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cur, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(SETTINGS + ".tmp", SETTINGS)


SETTINGS_LOCK = threading.RLock()                # several threads read-modify-write settings.json


def settings_set(**kv):
    """Change keys under the lock, so the phone, the live remote and background threads never lose
    each other's writes."""
    with SETTINGS_LOCK:
        cur = load_settings()
        cur.update(kv)
        save_settings(cur)
        return cur


def effective_rotate(c=None):
    """Active panel rotation (0, 90, 180, 270): settings.json override from control page, else eo1.conf."""
    v = load_settings().get("rotate")
    if v in (0, 90, 180, 270):
        return int(v)
    try:
        r = int((c or conf()).get("rotate", "90") or 0) % 360
        return r if r in (0, 90, 180, 270) else 90
    except ValueError:
        return 90


# ------------------------------------------------------------------ automatic brightness (APDS9300)
AUTO_FILE = "/run/eo1-auto-brightness.json"
# default from eo1.txt (auto_brightness=on|off, auto_curve=low|default|high; on since 3 Nov 2026), then the
# last choice from the app/server for this boot (/run)
AUTO = {"on": conf().get("auto_brightness", "off") == "on", "curve": conf().get("auto_curve", "default"),
        "lux": None, "level": None,
        # the range the light sensor may use and a nudge up or down, in % (the sensor sits behind the bezel and
        # reads low on some units, so the curve alone can be too dark)
        "min": 2, "max": 100, "offset": 0}
AUTO.update({k: v for k, v in load_settings().get("auto", {}).items() if k in ("min", "max", "offset")})
try:
    AUTO.update({k: v for k, v in json.load(open(AUTO_FILE)).items() if k in ("on", "curve")})
except (OSError, ValueError):
    pass


def auto_save():
    try:
        with open(AUTO_FILE, "w") as f:
            json.dump({"on": AUTO["on"], "curve": AUTO["curve"]}, f)
    except OSError:
        pass


class LightSensor:
    """The EO1's ambient light sensor: APDS9300 on I2C bus 1 at 0x29 (no kernel driver needed; the Android app
    read the same chip). Channel 0 = visible + IR, channel 1 = IR; lux by the datasheet's piecewise formula
    (402 ms integration, gain 1x: the chip's power-on defaults)."""
    BUS, ADDR, I2C_SLAVE = "/dev/i2c-1", 0x29, 0x0703

    def __init__(self):
        import fcntl
        self.fd = os.open(self.BUS, os.O_RDWR)
        try:
            fcntl.ioctl(self.fd, self.I2C_SLAVE, self.ADDR)
            os.write(self.fd, bytes([0x80, 0x03]))      # CONTROL: power on
        except OSError:
            os.close(self.fd)
            raise

    def word(self, reg):
        os.write(self.fd, bytes([0xA0 | reg]))          # command + word protocol
        b = os.read(self.fd, 2)
        if len(b) != 2:
            raise OSError("short I2C read from APDS9300 (%d bytes)" % len(b))
        return b[0] | b[1] << 8

    def lux(self):
        ch0, ch1 = self.word(0x0C), self.word(0x0E)
        if ch0 == 0:
            return 0.0
        r = ch1 / ch0
        if r <= 0.50:
            v = 0.0304 * ch0 - 0.062 * ch0 * r ** 1.4
        elif r <= 0.61:
            v = 0.0224 * ch0 - 0.031 * ch1
        elif r <= 0.80:
            v = 0.0128 * ch0 - 0.0153 * ch1
        elif r <= 1.30:
            v = 0.00146 * ch0 - 0.00112 * ch1
        else:
            v = 0.0
        return max(0.0, v)

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


def auto_curve(lux, mode):
    """The original Electric Objects lux -> backlight curves (6..255), as in the Android app (AutoBright.java)."""
    lux = max(0.0, lux)
    if lux <= 27:
        v = 4e-4 * (12 + lux) ** 3 + 8 if mode == "high" else 1.62e-4 * (21 + lux) ** 3 + 5
        if mode == "low":
            v = max(6, v * 0.6)
    elif lux <= 100:
        ratio = 220 if mode == "high" else 600 if mode == "low" else 300
        v = max(256.0 / ratio * lux, auto_curve(27, mode))
    else:
        v = ((30 * (lux - 80)) ** 0.5 + 93 if mode == "high" else (10 * (lux - 80)) ** 0.5 + 28 if mode == "low"
             else (10 * (lux - 80)) ** 0.5 + 70)
    i = max(6, min(255, round(v)))
    return 9 if i == 8 else i                     # the EO firmware skipped 8 (flicker)


DARK_SLEEP = "/run/eo1-dark-sleep"              # exists while the screen was put to sleep by dark-room detection
DARK_CFG = {"enabled": False, "lux": 2.0, "delay": 180}
_saved_dark = load_settings().get("darkSleep")
if isinstance(_saved_dark, dict):
    if "enabled" in _saved_dark:
        DARK_CFG["enabled"] = bool(_saved_dark["enabled"])
    if isinstance(_saved_dark.get("lux"), (int, float)) and not isinstance(_saved_dark.get("lux"), bool):
        DARK_CFG["lux"] = max(0.5, min(20.0, float(_saved_dark["lux"])))
    if isinstance(_saved_dark.get("delay"), (int, float)) and not isinstance(_saved_dark.get("delay"), bool):
        DARK_CFG["delay"] = max(30, min(1800, int(_saved_dark["delay"])))
DARK_STATE = {"dark_since": None, "bright_since": None, "snooze_until": 0.0}
DARK_WAKE_DELAY = 10.0                          # seconds of steady light before waking from dark-sleep


def dark_sleep_step(lux, now, screen_on, sleeping, manual_off, sched_off, cfg, state):
    """Pure state step for dark-room auto-sleep. Returns 'sleep', 'wake', or None."""
    if not cfg.get("enabled"):
        state["dark_since"] = None
        state["bright_since"] = None
        if sleeping and not screen_on and not manual_off and not sched_off:
            return "wake"
        return None
    if lux is None:
        return None
    thresh = float(cfg.get("lux", 2.0))
    delay = float(cfg.get("delay", 180))
    wake_thresh = max(thresh * 2.0, thresh + 2.0)
    if screen_on:
        state["bright_since"] = None
        if now < state.get("snooze_until", 0.0):
            state["dark_since"] = None
            return None
        if lux <= thresh:
            if state["dark_since"] is None:
                state["dark_since"] = now
            elif now - state["dark_since"] >= delay:
                state["dark_since"] = None
                return "sleep"
        else:
            state["dark_since"] = None
        return None
    # Screen is currently off: only auto-wake if dark-sleep turned it off (never override manual off or schedule)
    state["dark_since"] = None
    if not sleeping or manual_off or sched_off:
        state["bright_since"] = None
        return None
    if lux >= wake_thresh:
        if state["bright_since"] is None:
            state["bright_since"] = now
        elif now - state["bright_since"] >= DARK_WAKE_DELAY:
            state["bright_since"] = None
            return "wake"
    else:
        state["bright_since"] = None
    return None


def _in_schedule_off():
    if time.localtime().tm_year < 2025:
        return False
    try:
        sch = load_settings().get("schedule", {})
        if not sch.get("enabled"):
            return False
        t = time.localtime()
        now_min = t.tm_hour * 60 + t.tm_min
        return any(in_window(now_min, w) for w in sch.get("windows", []))
    except Exception:  # noqa: BLE001
        return False


LUX_FILE = "/run/eo1-lux"


def auto_thread():
    """Every half second: lux -> target level + dark-room auto-sleep; backlight ramps one step per 55 ms."""
    sensor, target, cur = None, None, None
    last_sched_check = 0.0
    last_lux_written = None
    sched_off = False
    while True:
        try:
            if sensor is None:
                sensor = LightSensor()
            AUTO["lux"] = round(sensor.lux(), 1)
            if last_lux_written is None or abs(AUTO["lux"] - last_lux_written) >= 0.5:
                try:
                    with open(LUX_FILE + ".tmp", "w") as lf:
                        lf.write(str(AUTO["lux"]))
                    os.replace(LUX_FILE + ".tmp", LUX_FILE)
                    last_lux_written = AUTO["lux"]
                except OSError:
                    pass
        except OSError:
            if sensor:
                sensor.close()
            sensor = None
            time.sleep(10)
            continue
        now_m = time.monotonic()
        sleeping = os.path.exists(DARK_SLEEP)
        if (DARK_CFG["enabled"] or sleeping) and now_m - last_sched_check >= 15.0:
            last_sched_check = now_m
            sched_off = _in_schedule_off()
        action = dark_sleep_step(
            AUTO["lux"], now_m, screen_is_on(), sleeping,
            os.path.exists(MANUAL_OFF), sched_off, DARK_CFG, DARK_STATE,
        )
        if action == "sleep":
            try:
                open(DARK_SLEEP, "w").close()
            except OSError:
                pass
            screen(False)
            target, cur = None, None
            time.sleep(0.5)
            continue
        if action == "wake":
            try:
                os.unlink(DARK_SLEEP)
            except OSError:
                pass
            screen(True)
        if not AUTO["on"] or not screen_is_on():
            target, cur = None, None
            time.sleep(0.5)
            continue
        t = auto_curve(AUTO["lux"], AUTO["curve"]) + AUTO["offset"] * 2.55
        t = int(round(min(max(t, AUTO["min"] * 2.55), max(AUTO["max"], AUTO["min"]) * 2.55)))
        cap = night_cap()
        if cap is not None:
            t = min(t, cap)
        if target is None or abs(t - target) >= 3 or (t != target and (t <= 12 or target <= 12)):
            target = t
        if cur is None:
            cur = current_brightness() or target
        if cap is not None and cur > cap:
            cur = cap
        end = time.monotonic() + 0.5
        while cur != target and time.monotonic() < end and AUTO["on"]:
            cur += 1 if cur < target else -1
            if cur == 8:
                cur += 1 if target > 8 else -1
            with SCREEN_LOCK:
                if not AUTO["on"] or not screen_is_on():
                    target, cur = None, None
                    break
                write_level(cur)
                AUTO["level"] = cur
            time.sleep(0.055)
        time.sleep(max(0.0, end - time.monotonic()))


# ------------------------------------------------------------------ optional local weather (Open-Meteo, cached in RAM)
WEATHER_FILE = "/run/eo1-weather.json"
WEATHER_NOW = threading.Event()
WEATHER_TTL = 1800                               # refresh at most every 30 min (~180 B gzipped)
_WMO_LABELS = {
    0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Cloudy",
    45: "Fog", 48: "Fog",
    51: "Drizzle", 53: "Drizzle", 55: "Drizzle", 56: "Freezing drizzle", 57: "Freezing drizzle",
    61: "Rain", 63: "Rain", 65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain",
    71: "Snow", 73: "Snow", 75: "Heavy snow", 77: "Snow",
    80: "Showers", 81: "Showers", 82: "Heavy showers",
    85: "Snow showers", 86: "Snow showers",
    95: "Storm", 96: "Storm", 99: "Storm",
}


def _http_get_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip", "User-Agent": "eo1bian/" + VERSION})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8"))


def read_weather_cache():
    try:
        return json.load(open(WEATHER_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        return None


def fetch_weather(lat, lon, unit="f"):
    """Fetch current temp + WMO condition from Open-Meteo and cache to /run/eo1-weather.json."""
    u = "celsius" if str(unit).lower().startswith("c") else "fahrenheit"
    url = (
        "https://api.open-meteo.com/v1/forecast?"
        + urllib.parse.urlencode({
            "latitude": "%.4f" % float(lat),
            "longitude": "%.4f" % float(lon),
            "current": "temperature_2m,weather_code",
            "temperature_unit": u,
        })
    )
    data = _http_get_json(url, timeout=8)
    cur = data.get("current") or {}
    temp = cur.get("temperature_2m")
    code = int(cur.get("weather_code") or 0)
    if temp is None:
        raise RuntimeError("no weather data returned")
    t_round = int(round(float(temp)))
    label = _WMO_LABELS.get(code, "")
    deg = "°C" if u == "celsius" else "°"
    text = ("%d%s %s" % (t_round, deg, label)).strip()
    out = {"temp": t_round, "unit": "c" if u == "celsius" else "f", "code": code,
           "label": label, "text": text, "at": int(time.time())}
    try:
        with open(WEATHER_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(out, f)
        os.replace(WEATHER_FILE + ".tmp", WEATHER_FILE)
    except OSError:
        pass
    return out


def weather_search(query):
    """Look up city coordinates via Open-Meteo Geocoding API (free, no key)."""
    q = _clean_text(query, 80)
    if len(q) < 2:
        return []
    url = "https://geocoding-api.open-meteo.com/v1/search?" + urllib.parse.urlencode(
        {"name": q, "count": 5, "language": "en", "format": "json"}
    )
    data = _http_get_json(url, timeout=8)
    out = []
    for r in data.get("results") or []:
        if "latitude" not in r or "longitude" not in r:
            continue
        parts = [p for p in (r.get("name"), r.get("admin1"), r.get("country_code")) if p]
        out.append({
            "place": ", ".join(parts)[:80],
            "lat": round(float(r["latitude"]), 4),
            "lon": round(float(r["longitude"]), 4),
        })
    return out


def weather_thread():
    """Refresh /run/eo1-weather.json every 30 min when corner-clock weather is enabled."""
    while True:
        try:
            wx = load_settings().get("weather") or {}
            if wx.get("enabled") and wx.get("lat") is not None and wx.get("lon") is not None:
                cur = read_weather_cache() or {}
                age = time.time() - float(cur.get("at") or 0)
                if age >= WEATHER_TTL or cur.get("unit") != wx.get("unit", "f"):
                    fetch_weather(wx["lat"], wx["lon"], wx.get("unit", "f"))
                    player_local_cmd("refresh")
        except Exception:  # noqa: BLE001 - offline or transient API failure
            pass
        WEATHER_NOW.wait(60)
        WEATHER_NOW.clear()


# ------------------------------------------------------------------ the frame's own control page and uploads
CONTROL_PAGE = "/usr/share/eo1/control.html"
SETUP_PAGE = "/usr/share/eo1/setup.html"         # Wi-Fi setup from a phone on the EO1's own network
PC_PAGE = "/usr/share/eo1/pc.html"               # "connect a computer": open eo1.local, type the 4-digit code
PAGE_FILES = {                                   # the control page as an app on the phone's home screen
    "/manifest.webmanifest": ("/usr/share/eo1/manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("/usr/share/eo1/sw.js", "application/javascript; charset=utf-8"),
    "/icon.svg": ("/usr/share/eo1/icon.svg", "image/svg+xml"),
    "/icon.png": ("/usr/share/eo1/icon.png", "image/png"),
}
FONT_DIR = "/usr/share/fonts/truetype/eo1bian"
FULL_FONTS = ("Inter-Medium.ttf", "Jost-Medium.ttf", "Fraunces-Soft.ttf")
PREVIEW_FONTS = tuple("preview-" + n for n in FULL_FONTS)
STATIC_CACHE_MAX = 32
_STATIC_CACHE = collections.OrderedDict()        # (path, mtime_ns, size) -> {"raw", "gz", "etag"}
_STATIC_LOCK = threading.Lock()


GALLERY_KEYS = ("github_repo", "github_branch", "source", "immich_url", "immich_albums")
IMMICH_KEY = STICK + "/state/immich-key"
BRANCH_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]{0,127}$")
GALLERY_CONF_LOCK = threading.Lock()
UPLOAD_DECODE_LOCK = threading.Lock()
SHEET_LOCK = threading.Lock()
SHEET_MAX_CACHE = 6


def valid_branch(branch):
    return bool(branch and BRANCH_RE.fullmatch(branch) and not branch.startswith("-")
                and ".." not in branch and not branch.endswith("/") and "//" not in branch)


def save_gallery_conf(**new):
    """The gallery settings (GitHub and Immich) into state/gallery.conf on the boot partition (they survive
    reboots; eo1-config reads them at boot) and, live, into eo1.conf."""
    with GALLERY_CONF_LOCK:
        cur = conf()
        vals = {k: str(new.get(k, cur.get(k, ""))).replace("\r", "").replace("\n", "") for k in GALLERY_KEYS}
        vals["github_branch"] = vals["github_branch"] if valid_branch(vals["github_branch"]) else "eo1"
        vals["source"] = vals["source"] or "auto"
        with open("/run/eo1-gallery.conf", "w") as f:
            f.write("".join("%s=%s\n" % (k, vals[k]) for k in GALLERY_KEYS))
        sh(["eo1-stick-write", "--put", "/run/eo1-gallery.conf", STICK + "/state/gallery.conf"], timeout=60)
        lines = [l for l in open(CONF).read().splitlines() if not l.startswith(tuple(k + "=" for k in GALLERY_KEYS))]
        lines += ["%s=%s" % (k, vals[k]) for k in GALLERY_KEYS]
        with open(CONF + ".tmp", "w") as f:
            f.write("\n".join(lines) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(CONF + ".tmp", CONF)
        return vals


def put_secret(value, dst):
    """A key or token onto the boot partition's state/ (never into a URL, never into eo1.txt)."""
    tmp = "/run/eo1-secret.tmp"
    try:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(value)
        rc, _, err = sh(["eo1-stick-write", "--put", tmp, dst], timeout=60)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if rc != 0:
        raise RuntimeError("could not save it: " + err.strip()[:120])


def clean_name(s):
    """A name typed on the phone, as a hostname: a-z, 0-9 and - (Kök -> kok, Living room -> living-room), at
    most 63 characters; "" when nothing usable is left."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:63].rstrip("-")


def eo1txt_with(data, key, value):
    """eo1.txt (bytes) with KEY=value: the first KEY= line, the one eo1-config reads, replaced, or one added at
    the end. Everything else stays byte for byte as the owner wrote it, line endings too (CRLF after Notepad)."""
    line = re.compile(rb"^[ \t]*" + re.escape(key.encode()) + rb"[ \t]*=[^\r\n]*", re.M)
    new = ("%s=%s" % (key, value)).encode()
    if line.search(data):
        return line.sub(lambda m: new, data, count=1)
    nl = b"\r\n" if b"\r\n" in data else b"\n"
    if data and not data.endswith(b"\n"):
        data += nl
    return data + new + nl


NAME_LOCK = threading.Lock()   # one rename at a time (a double tap, two phones): eo1.txt is read, then replaced


def set_name(name):
    """The EO1's name (from clean_name): hostname= in eo1.txt on the boot partition, which eo1-config applies at
    every boot, and right away the hostname, /etc/hosts and mDNS (NAME.local). An error text, or "" when done."""
    with NAME_LOCK:
        if name == socket.gethostname():
            return ""
        if not os.path.ismount(STICK):
            return "The boot partition is not mounted, so the name would not stay"
        try:
            with open(STICK + "/eo1.txt", "rb") as f:
                data = f.read()
        except FileNotFoundError:
            data = b""
        except OSError as e:
            return "Could not read eo1.txt: %s" % e
        fd, tmp = tempfile.mkstemp(prefix="eo1-eo1txt-", dir="/run")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(eo1txt_with(data, "hostname", name))
            rc, _, err = sh(["eo1-stick-write", "--put", tmp, STICK + "/eo1.txt"], timeout=60)
        finally:
            os.unlink(tmp)
        if rc != 0:
            return "Could not write eo1.txt: %s" % (err or "").strip()[-120:]
        return apply_name(name)


def apply_name(name):
    """The new name at once, as eo1-config sets it at boot."""
    with open("/etc/hostname", "w") as f:
        f.write(name + "\n")
    sh(["hostname", name])
    sh(["sed", "-i", "s/^127\\.0\\.1\\.1.*/127.0.1.1\\t%s/" % name, "/etc/hosts"])
    sh(["systemctl", "try-restart", "avahi-daemon.service"])   # it reads the hostname when it starts
    return ""


IMMICH_URL = re.compile(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?")
IMMICH_ID = re.compile(r"[0-9a-fA-F-]{36}")


_IMMICH_CACHE = collections.OrderedDict()        # (url, sha256(key)) -> (monotonic_ts, albums)
_IMMICH_CACHE_LOCK = threading.Lock()
IMMICH_CACHE_TTL = 60.0


def _read_http_body(resp):
    raw = resp.read()
    if (resp.headers.get("Content-Encoding") or "").lower().strip() == "gzip":
        raw = gzip.decompress(raw)
    return raw


def immich_albums(url, key, fresh=False):
    """The albums on an Immich server: [{id, name, count}] (the API key needs album.read)."""
    base = url.rstrip("/")
    ckey = (base, hashlib.sha256(key.encode("utf-8")).hexdigest())
    if not fresh:
        with _IMMICH_CACHE_LOCK:
            hit = _IMMICH_CACHE.get(ckey)
            if hit and time.monotonic() - hit[0] < IMMICH_CACHE_TTL:
                _IMMICH_CACHE.move_to_end(ckey)
                return [dict(a) for a in hit[1]]
    hdrs = {"x-api-key": key, "Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": "eo1"}
    req = urllib.request.Request(base + "/api/albums", headers=hdrs)
    with urllib.request.urlopen(req, timeout=20) as r:
        albums = json.loads(_read_http_body(r))
    shared = []
    try:                                         # albums shared with this user too
        req2 = urllib.request.Request(req.full_url + "?shared=true", headers=hdrs)
        with urllib.request.urlopen(req2, timeout=20) as r:
            shared = json.loads(_read_http_body(r))
    except Exception:  # noqa: BLE001 - only the own albums then
        pass
    seen, out = set(), []
    for a in albums + shared:
        if a.get("id") in seen:
            continue
        seen.add(a.get("id"))
        out.append({"id": a.get("id"), "name": a.get("albumName") or "", "count": a.get("assetCount", 0)})
    out = sorted(out, key=lambda a: a["name"].lower())
    with _IMMICH_CACHE_LOCK:
        _IMMICH_CACHE[ckey] = (time.monotonic(), [dict(a) for a in out])
        _IMMICH_CACHE.move_to_end(ckey)
        while len(_IMMICH_CACHE) > 8:
            _IMMICH_CACHE.popitem(last=False)
    return out


def gallery_space():
    """The gallery partition in MB: a GitHub gallery takes about twice its size (git's packed copy + the files)."""
    try:
        st = os.statvfs("/media/eo1gallery")
        return {"totalMB": st.f_blocks * st.f_frsize // 2 ** 20, "freeMB": st.f_bavail * st.f_frsize // 2 ** 20}
    except OSError:
        return None


def cpu_temp():
    try:
        return round(int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000, 1)
    except (OSError, ValueError):
        return None
UPLOADS = "/media/eo1gallery/uploads"            # pictures sent from the phone, shown with the frame's own gallery
PLAYER_CMD = "/run/eo1-player-cmd"               # next/prev for the player's own slideshow


def uploads_index():
    try:
        return json.load(open(os.path.join(UPLOADS, "index.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return []


UPLOADS_LOCK = threading.RLock()


def uploads_save(items):
    tmp = os.path.join(UPLOADS, "index.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, os.path.join(UPLOADS, "index.json"))


def _clean_text(s, limit=80):
    return " ".join(str(s or "").split())[:limit]


def _clean_fit(v):
    return v if v in ("auto", "contain", "cover") else "auto"


def _clean_focal(fx, fy):
    """Parse normalized focal point (fx, fy) in [0..1]. Returns [fx, fy] or None if invalid/center."""
    try:
        x = round(max(0.0, min(1.0, float(fx))), 3)
        y = round(max(0.0, min(1.0, float(fy))), 3)
    except (TypeError, ValueError):
        return None
    if abs(x - 0.5) < 0.002 and abs(y - 0.5) < 0.002:
        return None
    return [x, y]


_MONTHS = ("", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _format_exif_date(raw):
    """Convert EXIF timestamp ('YYYY:MM:DD HH:MM:SS' or 'YYYY-MM-DD...') to short 'Mon YYYY'."""
    m = re.match(r"\s*(\d{4})[:\-](\d{2})[:\-](\d{2})", str(raw or ""))
    if not m:
        return ""
    yr, mo = int(m.group(1)), int(m.group(2))
    if not (1970 <= yr <= 2100 and 1 <= mo <= 12):
        return ""
    return "%s %d" % (_MONTHS[mo], yr)


def _extract_exif_date(im):
    """Read capture date from Pillow image EXIF (DateTimeOriginal / DateTimeDigitized / DateTime)."""
    try:
        exif = im.getexif()
        if not exif:
            return ""
        # Check ExifIFD (0x8769) first for DateTimeOriginal (36867) / DateTimeDigitized (36868)
        sub = exif.get_ifd(0x8769) if hasattr(exif, "get_ifd") else {}
        for tag in (36867, 36868):
            val = sub.get(tag) if isinstance(sub, dict) else None
            if val:
                d = _format_exif_date(val)
                if d:
                    return d
        for tag in (36867, 36868, 306):
            val = exif.get(tag)
            if val:
                d = _format_exif_date(val)
                if d:
                    return d
    except Exception:  # noqa: BLE001
        pass
    return ""


def _mp4_info(data):
    """Lightweight pure-Python MP4 inspector: returns {'valid': bool, 'h264': bool, 'width': int, 'height': int}."""
    info = {"valid": False, "h264": False, "width": 0, "height": 0}
    if not isinstance(data, (bytes, bytearray)) or len(data) < 16 or data[4:8] != b"ftyp":
        return info
    info["valid"] = True
    # Check for H.264 sample entry (avc1/avc3/avcC) and extract visual dimensions from tkhd/avc1
    info["h264"] = (b"avc1" in data or b"avc3" in data or b"avcC" in data)
    # Parse video sample entry (avc1/avc3) width & height (at offset +32/+34 inside sample entry box)
    for tag in (b"avc1", b"avc3"):
        idx = data.find(tag)
        if idx >= 4 and idx + 36 <= len(data):
            w = int.from_bytes(data[idx + 28:idx + 30], "big")
            h = int.from_bytes(data[idx + 30:idx + 32], "big")
            if 16 <= w <= 8192 and 16 <= h <= 8192:
                info["width"], info["height"] = w, h
                break
    return info


def _extract_motion_mp4(data):
    """Extract appended MP4 video bytes from a Pixel Motion Photo / MicroVideo JPEG, or None."""
    if not isinstance(data, (bytes, bytearray)) or not data.startswith(b"\xff\xd8"):
        return None
    # Pixel Motion Photos append an MP4 starting with a 4-byte size + b'ftyp' after the JPEG EOI
    pos = data.find(b"ftyp", 32)
    while pos != -1:
        start = pos - 4
        if start > 64:
            box_sz = int.from_bytes(data[start:pos], "big")
            if 16 <= box_sz <= 128 and start + box_sz <= len(data):
                return bytes(data[start:])
        pos = data.find(b"ftyp", pos + 4)
    return None


def _parse_multipart(content_type, body):
    """Parse multipart/form-data without deprecated cgi module. Returns (fields_dict, files_list[(field, filename, ctype, data)])."""
    from email.parser import BytesParser
    from email.policy import default as email_default
    fields = {}
    files = []
    if not content_type or "multipart/form-data" not in content_type.lower():
        return fields, files
    header = ("Content-Type: %s\r\nMIME-Version: 1.0\r\n\r\n" % content_type).encode("latin-1", "replace")
    msg = BytesParser(policy=email_default).parsebytes(header + body)
    if not msg.is_multipart():
        return fields, files
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        fname = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if fname is not None:
            files.append((name, fname, part.get_content_type() or "application/octet-stream", payload))
        else:
            fields[name] = payload.decode("utf-8", "replace")
    return fields, files


def _write_atomic(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _save_poster_jpeg(poster_bytes, dst_path):
    """Save a poster image (from uploaded poster bytes or a dark fallback card) as full-quality JPEG."""
    from PIL import Image, ImageOps
    im = None
    if poster_bytes:
        try:
            im = Image.open(io.BytesIO(poster_bytes))
            im = ImageOps.exif_transpose(im) or im
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                bg = Image.new("RGB", im.size, (0, 0, 0))
                bg.paste(im, mask=im.getchannel("A"))
                im = bg
            im = im.convert("RGB")
            w, h = im.size
            s = min(2560 / max(w, h), 1920 / min(w, h))
            if s < 1:
                im = im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS, reducing_gap=3.0)
        except Exception:  # noqa: BLE001
            im = None
    if im is None:
        im = Image.new("RGB", (1080, 1920), (20, 17, 15))
    tmp = dst_path + ".tmp"
    try:
        im.save(tmp, "JPEG", quality=92, subsampling=0, optimize=True)
        with open(tmp, "rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, dst_path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_upload(data, name, album="", artist="", fit="auto", title="", date="", focal=None, poster=None):
    """A picture (or H.264 MP4 video / Pixel Motion Photo) from the phone or Mac -> stored on the
    gallery partition at full Q92 4:4:4 quality. Returns the new entry."""
    from PIL import Image, ImageOps, UnidentifiedImageError
    if not os.path.ismount("/media/eo1gallery"):
        raise RuntimeError("the gallery storage is not mounted")
    if os.statvfs("/media/eo1gallery").f_bavail * os.statvfs("/media/eo1gallery").f_frsize < 10 * 1024 * 1024:
        raise RuntimeError("not enough free space on gallery storage")
    os.makedirs(UPLOADS, exist_ok=True)
    ext = os.path.splitext(name or "")[1].lower()
    is_video_upload = ext in (".mp4", ".mov", ".m4v") or (len(data) >= 12 and data[4:8] == b"ftyp")
    clean_title = _clean_text(title, 80) or _clean_text(
        os.path.splitext(os.path.basename(name or ""))[0].replace("_", " "), 80
    ) or ("Video clip" if is_video_upload else "From your phone")
    clean_album = _clean_text(album, 60)
    clean_artist = _clean_text(artist, 80)
    clean_date = _clean_text(date, 40)
    clean_fit = _clean_fit(fit)
    clean_focal = _clean_focal(focal[0], focal[1]) if isinstance(focal, (list, tuple)) and len(focal) == 2 else None

    if is_video_upload:
        mp4 = _mp4_info(data)
        if not mp4["valid"]:
            raise RuntimeError("unsupported video format — upload an H.264 MP4 file")
        with UPLOAD_DECODE_LOCK, UPLOADS_LOCK:
            uid = "%d" % int(time.time() * 1000)
            while os.path.exists(os.path.join(UPLOADS, uid + ".jpg")) or os.path.exists(os.path.join(UPLOADS, uid + ".mp4")):
                uid = "%d" % (int(uid) + 1)
            _write_atomic(os.path.join(UPLOADS, uid + ".mp4"), data)
            _save_poster_jpeg(poster, os.path.join(UPLOADS, uid + ".jpg"))
            entry = {"id": uid, "type": "video", "title": clean_title, "added": int(time.time())}
            if clean_album and clean_album != PHONE_ALBUM:
                entry["album"] = clean_album
            if clean_artist:
                entry["artist"] = clean_artist
            if clean_date:
                entry["date"] = clean_date
            if clean_fit != "auto":
                entry["fit"] = clean_fit
            if clean_focal:
                entry["focal"] = clean_focal
            items = uploads_index()
            items.append(entry)
            uploads_save(items)
        return entry

    with UPLOAD_DECODE_LOCK:
        try:
            im = Image.open(io.BytesIO(data))
        except UnidentifiedImageError as ex:
            if ext in (".heic", ".heif"):
                raise RuntimeError("HEIC image could not be decoded on the EO1 — try uploading from Safari or as JPEG") from ex
            raise
        if not clean_date:
            clean_date = _extract_exif_date(im)
        # Pixel Motion Photo: extract embedded MP4 if it is ready for native 1920x1080 H.264 playback
        motion_mp4 = _extract_motion_mp4(data)
        motion_playable = False
        if motion_mp4:
            mi = _mp4_info(motion_mp4)
            motion_playable = mi["valid"] and mi["h264"] and mi["width"] == 1920 and mi["height"] == 1080
        if im.format == "JPEG":
            im.draft("RGB", (2560 * 2, 2560 * 2))
        im = ImageOps.exif_transpose(im) or im
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (0, 0, 0))
            bg.paste(im, mask=im.getchannel("A"))
            im = bg
        im = im.convert("RGB")
        w, h = im.size
        s = min(2560 / max(w, h), 1920 / min(w, h))
        if s < 1:
            im = im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS, reducing_gap=3.0)
        with UPLOADS_LOCK:
            uid = "%d" % int(time.time() * 1000)
            while os.path.exists(os.path.join(UPLOADS, uid + ".jpg")) or os.path.exists(os.path.join(UPLOADS, uid + ".mp4")):
                uid = "%d" % (int(uid) + 1)
            path = os.path.join(UPLOADS, uid + ".jpg")
            tmp = path + ".tmp"
            try:
                im.save(tmp, "JPEG", quality=92, subsampling=0, optimize=True)
                with open(tmp, "rb") as f:
                    os.fsync(f.fileno())
                os.replace(tmp, path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            entry = {"id": uid, "title": clean_title, "added": int(time.time())}
            if motion_playable:
                _write_atomic(os.path.join(UPLOADS, uid + ".mp4"), motion_mp4)
                entry["type"] = "video"
            if clean_album and clean_album != PHONE_ALBUM:
                entry["album"] = clean_album
            if clean_artist:
                entry["artist"] = clean_artist
            if clean_date:
                entry["date"] = clean_date
            if clean_fit != "auto":
                entry["fit"] = clean_fit
            if clean_focal:
                entry["focal"] = clean_focal
            items = uploads_index()
            items.append(entry)
            uploads_save(items)
    return entry


def bulk_uploads(ids, action, album="", fit="auto"):
    """Apply an atomic bulk action ('move', 'fit', or 'delete') to uploaded picture IDs. Returns affected count."""
    wanted = {str(i) for i in ids if isinstance(i, str) and i.isdigit()}
    if not wanted:
        return 0
    with UPLOADS_LOCK:
        items = uploads_index()
        changed = 0
        if action == "delete":
            keep = []
            for e in items:
                if e.get("id") in wanted:
                    changed += 1
                    for ext in (".jpg", ".mp4"):
                        try:
                            os.remove(os.path.join(UPLOADS, e["id"] + ext))
                        except OSError:
                            pass
                else:
                    keep.append(e)
            if changed:
                uploads_save(keep)
            return changed
        clean_alb = _clean_text(album, 60)
        clean_fit = _clean_fit(fit)
        for e in items:
            if e.get("id") not in wanted:
                continue
            changed += 1
            if action == "move":
                if clean_alb and clean_alb != PHONE_ALBUM:
                    e["album"] = clean_alb
                else:
                    e.pop("album", None)
            elif action == "fit":
                if clean_fit != "auto":
                    e["fit"] = clean_fit
                else:
                    e.pop("fit", None)
        if changed:
            uploads_save(items)
        return changed


def rename_upload_album(old_name, new_name):
    """Rename a custom upload album across all matching photos and active album filter. Returns updated count."""
    old_clean = _clean_text(old_name, 60)
    new_clean = _clean_text(new_name, 60)
    if not old_clean or old_clean == PHONE_ALBUM or not new_clean or old_clean == new_clean:
        return 0
    with UPLOADS_LOCK:
        items = uploads_index()
        changed = 0
        for e in items:
            if e.get("album") == old_clean:
                changed += 1
                if new_clean == PHONE_ALBUM:
                    e.pop("album", None)
                else:
                    e["album"] = new_clean
        if changed:
            uploads_save(items)
    if changed:
        with SETTINGS_LOCK:
            cur = load_settings()
            albs = cur.get("albums")
            if isinstance(albs, list) and old_clean in albs:
                mapped = [new_clean if a == old_clean else a for a in albs]
                cur["albums"] = list(dict.fromkeys(mapped))
                save_settings(cur)
    return changed


def reorder_uploads(order_ids):
    """Reorder uploaded photos according to order_ids (subset-safe: only reorders slots of the listed IDs)."""
    wanted = [str(i) for i in order_ids if isinstance(i, str) and i.isdigit()]
    if not wanted:
        return False
    with UPLOADS_LOCK:
        items = uploads_index()
        by_id = {e.get("id"): e for e in items}
        ordered = [by_id[i] for i in wanted if i in by_id]
        if len(ordered) < 2:
            return False
        wanted_set = {e["id"] for e in ordered}
        it = iter(ordered)
        merged = [next(it) if e.get("id") in wanted_set else e for e in items]
        uploads_save(merged)
        return True


class _ChunkedWriter:
    """Minimal HTTP/1.1 Transfer-Encoding: chunked writer for streaming large backups with O(1) RAM."""

    def __init__(self, wfile):
        self.wfile = wfile

    def write(self, data):
        if data:
            self.wfile.write(("%x\r\n" % len(data)).encode("ascii") + data + b"\r\n")
        return len(data)

    def flush(self):
        self.wfile.flush()

    def finish(self):
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


_BACKUP_MEDIA_RE = re.compile(r"^uploads/[0-9]+\.(jpg|mp4)$")


def build_backup_tar(fileobj, include_photos=True):
    """Stream an EO1bian backup .tar.gz (settings, hidden list, eo1.conf, and optionally all uploads) into fileobj."""
    import tarfile
    meta = json.dumps({
        "format": 1,
        "version": VERSION,
        "hostname": socket.gethostname(),
        "created": int(time.time()),
        "include_photos": bool(include_photos),
    }, indent=2).encode("utf-8")
    with tarfile.open(fileobj=fileobj, mode="w|gz", compresslevel=1) as tf:
        def _add_bytes(arcname, raw):
            ti = tarfile.TarInfo(arcname)
            ti.size = len(raw)
            ti.mtime = int(time.time())
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(raw))

        def _add_file(path, arcname):
            if os.path.isfile(path):
                tf.add(path, arcname=arcname, recursive=False)

        _add_bytes("backup-meta.json", meta)
        with SETTINGS_LOCK:
            _add_file(SETTINGS, "settings.json")
        with HIDDEN_LOCK:
            _add_file(HIDDEN, "hidden.json")
        _add_file(CONF, "eo1.conf")
        if include_photos:
            with UPLOADS_LOCK:
                items = uploads_index()
                _add_file(os.path.join(UPLOADS, "index.json"), "uploads/index.json")
                for e in items:
                    uid = str(e.get("id") or "")
                    if not uid.isdigit():
                        continue
                    for ext in (".jpg", ".mp4"):
                        p = os.path.join(UPLOADS, uid + ext)
                        if os.path.isfile(p):
                            _add_file(p, "uploads/" + uid + ext)


def restore_backup_tar(tar_path):
    """Validate and atomically restore settings.json, hidden.json, and uploads/* from a backup .tar.gz archive.
    Leaves active eo1.conf Wi-Fi credentials untouched so a restore cannot lock out network access."""
    import shutil
    import tarfile
    restored = {"settings": False, "hidden": False, "uploads": 0}
    with tarfile.open(tar_path, "r:gz") as tf:
        members = tf.getmembers()
        if not members or len(members) > 5000:
            raise ValueError("backup archive is empty or has too many entries")
        # First pass: strict security validation of every archive member before writing anything
        by_name = {}
        for m in members:
            name = m.name.lstrip("./")
            if not name or name.startswith("/") or ".." in name.split("/") or not m.isfile():
                raise ValueError("unsupported or unsafe entry in backup: %s" % m.name)
            if name not in ("backup-meta.json", "settings.json", "hidden.json", "eo1.conf", "uploads/index.json") \
                    and not _BACKUP_MEDIA_RE.fullmatch(name):
                raise ValueError("unexpected entry in backup: %s" % name)
            if m.size > 64 * 1024 * 1024:
                raise ValueError("entry too large in backup: %s" % name)
            by_name[name] = m

        if "backup-meta.json" in by_name:
            meta = json.loads(tf.extractfile(by_name["backup-meta.json"]).read().decode("utf-8"))
            if not isinstance(meta, dict) or meta.get("format") != 1:
                raise ValueError("unsupported backup format")

        if "settings.json" in by_name:
            raw_s = json.loads(tf.extractfile(by_name["settings.json"]).read().decode("utf-8"))
            if not isinstance(raw_s, dict):
                raise ValueError("settings.json in backup is not a JSON object")
            os.makedirs(os.path.dirname(SETTINGS) or ".", exist_ok=True)
            with SETTINGS_LOCK:
                save_settings(raw_s)
            restored["settings"] = True
            # Reload in-memory dark-sleep and auto-brightness range settings
            sd = raw_s.get("darkSleep")
            if isinstance(sd, dict):
                if "enabled" in sd:
                    DARK_CFG["enabled"] = bool(sd["enabled"])
                if isinstance(sd.get("lux"), (int, float)) and not isinstance(sd.get("lux"), bool):
                    DARK_CFG["lux"] = max(0.5, min(20.0, float(sd["lux"])))
                if isinstance(sd.get("delay"), (int, float)) and not isinstance(sd.get("delay"), bool):
                    DARK_CFG["delay"] = max(30, min(1800, int(sd["delay"])))
            sa = raw_s.get("auto")
            if isinstance(sa, dict):
                for k in ("min", "max", "offset"):
                    if k in sa and isinstance(sa[k], (int, float)) and not isinstance(sa[k], bool):
                        AUTO[k] = int(sa[k])

        if "hidden.json" in by_name:
            raw_h = json.loads(tf.extractfile(by_name["hidden.json"]).read().decode("utf-8"))
            if not isinstance(raw_h, list):
                raise ValueError("hidden.json in backup is not a JSON list")
            os.makedirs(os.path.dirname(HIDDEN) or ".", exist_ok=True)
            with HIDDEN_LOCK:
                hidden_save(raw_h)
            restored["hidden"] = True

        if "uploads/index.json" in by_name:
            raw_u = json.loads(tf.extractfile(by_name["uploads/index.json"]).read().decode("utf-8"))
            if not isinstance(raw_u, list) or not all(isinstance(e, dict) and str(e.get("id", "")).isdigit() for e in raw_u):
                raise ValueError("uploads/index.json in backup is invalid")
            os.makedirs(UPLOADS, exist_ok=True)
            with UPLOADS_LOCK:
                for name, m in by_name.items():
                    if _BACKUP_MEDIA_RE.fullmatch(name):
                        dst = os.path.join(UPLOADS, os.path.basename(name))
                        tmp = dst + ".tmp"
                        with tf.extractfile(m) as src, open(tmp, "wb") as out:
                            shutil.copyfileobj(src, out, 65536)
                            out.flush()
                            os.fsync(out.fileno())
                        os.replace(tmp, dst)
                uploads_save(raw_u)
                restored["uploads"] = len(raw_u)
    return restored


HIDDEN = "/media/eo1gallery/hidden.json"        # items hidden from the phone: [{"id", "title"}], kept on the frame


def hidden_list():
    try:
        return json.load(open(HIDDEN, encoding="utf-8"))
    except (OSError, ValueError):
        return []


def item_titles():
    """id -> title of everything the frame's own slideshow knows (gallery and uploads), for the hidden list."""
    out = {}
    try:
        gal = os.path.join("/media/eo1gallery", open("/media/eo1gallery/active").read().strip())
        for it in json.load(open(os.path.join(gal, "manifest.json"), encoding="utf-8")).get("items", []):
            out["local-" + it["id"]] = it.get("title") or ""
    except (OSError, ValueError):
        pass
    for e in uploads_index():
        out["local-up-" + e["id"]] = e.get("title") or ""
    return out


PHONE_ALBUM = "Your pictures"                    # the same name as in the player


def albums_info():
    """The albums the frame has (how many pictures, how many of them hidden) and which ones play."""
    counts, default, items, origin = {}, [], [], "github"
    gallery_albums = set()
    try:
        gal = os.path.join("/media/eo1gallery", open("/media/eo1gallery/active").read().strip())
        m = json.load(open(os.path.join(gal, "manifest.json"), encoding="utf-8"))
        default = m.get("settings", {}).get("albums") or []
        origin = "github" if "github" in gal else "immich" if m.get("from") == "immich" else "server"
        for it in m.get("items", []):
            ak = it.get("album") or ""
            gallery_albums.add(ak)
            items.append((ak, "local-" + it["id"], origin))
    except (OSError, ValueError, KeyError):
        pass
    for e in uploads_index():
        ak = e.get("album") or PHONE_ALBUM
        items.append((ak, "local-up-" + e["id"], origin if ak in gallery_albums else "phone"))
    hid = {e["id"] for e in hidden_list()}
    for key, iid, src in items:
        a = counts.setdefault(key, {"name": key or "Gallery", "key": key, "count": 0, "hidden": 0, "source": src})
        a["count"] += 1
        a["hidden"] += iid in hid
    chosen = load_settings().get("albums")
    return {"albums": sorted(counts.values(), key=lambda a: a["name"].lower()),
            "albumsOn": default if chosen is None else chosen}


def album_items(album=None):
    """The pictures the frame has, in gallery order: [(id "local-...", title, album, file path)], optionally of one
    album. Gallery pictures, a video's poster for a video, and the phone's uploads."""
    out = []
    try:
        gal = os.path.join("/media/eo1gallery", open("/media/eo1gallery/active").read().strip())
        for it in json.load(open(os.path.join(gal, "manifest.json"), encoding="utf-8")).get("items", []):
            f = it.get("poster") if it.get("type") == "video" else it.get("file")
            if f:
                out.append(("local-" + it["id"], it.get("title") or "", it.get("album") or "", os.path.join(gal, f)))
    except (OSError, ValueError, KeyError):
        pass
    for e in uploads_index():
        out.append(("local-up-" + e["id"], e.get("title") or "", e.get("album") or PHONE_ALBUM,
                    os.path.join(UPLOADS, e["id"] + ".jpg")))
    return [x for x in out if album is None or x[2] == album]


# Contact sheet cell dimensions are multiples of 16 so every tile seam lands on a JPEG 16x16 MCU boundary
# (preventing chroma/DCT ringing from bleeding across neighboring thumbnails).
SHEET_COLS, SHEET_W, SHEET_H = 4, 128, 224            # portrait: 4 across, ~9:16 cells
SHEET_LAND_COLS, SHEET_LAND_W, SHEET_LAND_H = 3, 224, 128  # landscape: 3 across, ~16:9 cells


SHEET_DIR = "/run"


def _evict_sheet_cache(keep_path, run_dir=None):
    """Keep at most SHEET_MAX_CACHE cached album contact sheets in /run (tmpfs)."""
    run_dir = SHEET_DIR if run_dir is None else run_dir
    sheets = []
    for p in glob.glob(os.path.join(run_dir, "eo1-sheet-*.jpg")):
        try:
            sheets.append((os.path.getmtime(p), p))
        except OSError:
            pass
    sheets.sort(reverse=True)
    for _, p in sheets[SHEET_MAX_CACHE:]:
        if p != keep_path:
            try:
                os.unlink(p)
            except OSError:
                pass


def album_sheet(album, limit=80, landscape=False, include_img=True):
    """One JPEG with small pictures of an album (for the picture browser) and the ids in its order.
    Cached in /run until the album or cell geometry changes."""
    import base64
    from PIL import Image, ImageOps
    cols, w, h = (SHEET_LAND_COLS, SHEET_LAND_W, SHEET_LAND_H) if landscape else (SHEET_COLS, SHEET_W, SHEET_H)
    items = album_items(album)[:limit]
    key = hashlib.sha1(json.dumps([album, cols, w, h] + [i[0] for i in items]).encode()).hexdigest()[:16]
    cache = os.path.join(SHEET_DIR, "eo1-sheet-%s.jpg" % key)
    raw = None
    with SHEET_LOCK:
        if not os.path.exists(cache):
            rows = max(1, (len(items) + cols - 1) // cols)
            sheet = Image.new("RGB", (cols * w, rows * h), (20, 17, 15))
            for n, (_, _, _, path) in enumerate(items):
                try:
                    with Image.open(path) as im:
                        im.draft("RGB", (w * 2, h * 2))
                        im = ImageOps.exif_transpose(im)
                        im = ImageOps.fit(im.convert("RGB"), (w, h))
                        sheet.paste(im, ((n % cols) * w, (n // cols) * h))
                except Exception:  # noqa: BLE001 - one unreadable picture leaves its cell dark
                    pass
            tmp = cache + ".tmp"
            try:
                sheet.save(tmp, "JPEG", quality=62, subsampling=0, optimize=True, progressive=True)
                os.replace(tmp, cache)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            _evict_sheet_cache(cache)
        else:
            try:
                os.utime(cache, None)
            except OSError:
                pass
        if include_img:
            with open(cache, "rb") as f:
                raw = f.read()
    res = {"album": album, "cols": cols, "w": w, "h": h, "key": key,
           "items": [{"id": i[0], "title": i[1]} for i in items]}
    if include_img and raw is not None:
        res["img"] = base64.b64encode(raw).decode()
    return res


HIDDEN_LOCK = threading.RLock()
INSTALL_LOCK = threading.Lock()
UPDATE_LOCK = threading.Lock()
CMD_LOCK = threading.Lock()


def hidden_save(items):
    with HIDDEN_LOCK:
        with open(HIDDEN + ".tmp", "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(HIDDEN + ".tmp", HIDDEN)


def player_local_cmd(cmd):
    """next/prev for the player's own slideshow (gallery or uploads), then wake it"""
    with CMD_LOCK:
        with open(PLAYER_CMD + ".tmp", "w") as f:
            f.write(cmd)
        os.replace(PLAYER_CMD + ".tmp", PLAYER_CMD)
    pid = native_player()
    if pid:
        try:
            os.kill(pid, signal.SIGUSR1)
        except OSError:                          # restarted between the lookup and the signal
            pass


def read_install():
    """/run/eo1-install.json, or None: never an error while eo1-install-run swaps the file."""
    try:
        return json.load(open("/run/eo1-install.json"))
    except (OSError, ValueError):
        return None


def emmc_installable():
    """True when an internal eMMC target partition (Android DATA or existing eo1emmc) is present."""
    return os.path.exists("/dev/disk/by-label/DATA") or os.path.exists("/dev/disk/by-label/eo1emmc")


TS_DIR = "/media/eo1gallery/tailscale"           # remote access: Tailscale's state, and "enabled" when it is on
_ts_cache = {"at": 0.0, "v": {"state": "off"}}


def ts_status(fresh=False):
    """Remote access for the control page: state off / starting / login (authUrl) / on (name, ip)."""
    if not fresh and time.time() - _ts_cache["at"] < 8:
        return _ts_cache["v"]
    v = {"state": "off"}
    if os.path.exists(TS_DIR + "/enabled"):
        v = {"state": "starting"}
        try:
            r = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=6)
            j = json.loads(r.stdout or "{}")
            be, me = j.get("BackendState", ""), j.get("Self") or {}
            if be == "Running":
                v = {"state": "on", "name": (me.get("DNSName") or "").rstrip("."),
                     "ip": next((a for a in me.get("TailscaleIPs") or [] if "." in a), "")}
            elif j.get("AuthURL"):
                v = {"state": "login", "authUrl": j["AuthURL"]}
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    _ts_cache.update(at=time.time(), v=v)
    return v


def ts_set(mode):
    """on: start Tailscale and ask for a login link; off: stop it (stays signed in); forget: sign out too."""
    if mode == "on":
        os.makedirs(TS_DIR, exist_ok=True)
        open(TS_DIR + "/enabled", "w").close()
        sh(["systemctl", "start", "tailscaled.service"], timeout=30)
        for _ in range(20):                       # the daemon's socket
            if os.path.exists("/run/tailscale/tailscaled.sock"):
                break
            time.sleep(0.5)
        # "up" waits until the owner has signed in, so it runs on its own; the login link shows in the status
        subprocess.Popen(["tailscale", "up", "--hostname", socket.gethostname() or "eo1"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(16):
            if ts_status(fresh=True)["state"] in ("login", "on"):
                break
            time.sleep(0.5)
    else:
        if mode == "forget":
            sh(["tailscale", "logout"], timeout=20)
        else:
            sh(["tailscale", "down"], timeout=20)
        try:
            os.remove(TS_DIR + "/enabled")
        except OSError:
            pass
        sh(["systemctl", "stop", "tailscaled.service"], timeout=30)
    return ts_status(fresh=True)


WELCOME_PICTURE = "/usr/share/eo1/eo1bian-main.png"


def local_api(cmd, raw=False, **params):
    """The agent's own API from inside (the live remote uses it: the same rules as the control page)."""
    q = urllib.parse.urlencode(dict(params, cmd=cmd, token=conf().get("token", "eo1")))
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/?%s" % (PORT, q), timeout=30) as r:
            j = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        j = json.loads(e.read().decode() or "{}")
    return j if raw else j.get("statustext", "")


def qr_png(text, scale=8):
    """A QR code as 1-bit PNG (the control page shows the live remote's pairing link with it)."""
    import qrcodegen
    from PIL import Image
    q = qrcodegen.QrCode.encode_text(text, qrcodegen.QrCode.Ecc.MEDIUM)
    n = q.get_size()
    im = Image.new("1", (n + 8, n + 8), 1)
    for y in range(n):
        for x in range(n):
            if q.get_module(x, y):
                im.putpixel((x + 4, y + 4), 0)
    im = im.resize(((n + 8) * scale, (n + 8) * scale), Image.NEAREST)
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def welcome_upload_thread():
    """Once per EO1: the EO1bian picture becomes one of the owner's pictures (title "EO1bian"), so it stays in the
    slideshow after setup; deleting it on the control page is final (settings "welcomeAdded")."""
    for _ in range(120):                       # the gallery partition may mount a little after the agent starts
        try:
            cur = load_settings()
            if os.path.ismount("/media/eo1gallery"):
                # settings.json may mount after the agent started: the saved range applies as soon as it is there
                AUTO.update({k: v for k, v in cur.get("auto", {}).items() if k in ("min", "max", "offset")})
            if cur.get("welcomeAdded"):
                return
            if os.path.ismount("/media/eo1gallery"):
                save_upload(open(WELCOME_PICTURE, "rb").read(), "EO1bian")
                settings_set(welcomeAdded=True)
                return
        except Exception:  # noqa: BLE001 - try again later
            pass
        time.sleep(10)


# commands after which the EO1bian picture shown after setup gives way at once (the owner is doing something)
WELCOME_ENDS = {"next", "prev", "hide", "unhide", "deleteUpload", "titles", "gallery", "interval", "screenOff"}


def end_welcome():
    """The owner acted on the control page: stop showing the EO1bian picture that follows the first setup."""
    p = "/run/eo1-setup-done.json"
    try:
        st = json.load(open(p))
        if st.get("welcomeDone"):
            return
        st["welcomeDone"] = True
        with open(p + ".tmp", "w") as f:
            json.dump(st, f)
        os.replace(p + ".tmp", p)
        pid = native_player()
        if pid:
            os.kill(pid, signal.SIGUSR1)
    except (OSError, ValueError):
        pass


def dismiss_qr():
    """Dismiss the active QR/address overlay immediately and wake the player back to pictures."""
    p = "/run/eo1-setup-done.json"
    try:
        st = json.load(open(p))
        if st.get("dismissed"):
            return
        st["dismissed"] = True
        with open(p + ".tmp", "w") as f:
            json.dump(st, f)
        os.replace(p + ".tmp", p)
        pid = native_player()
        if pid:
            os.kill(pid, signal.SIGUSR1)
    except (OSError, ValueError):
        pass


SCHEDULE_WAKE = threading.Event()


def in_window(now_min, w):
    off = int(w["off"][:2]) * 60 + int(w["off"][3:])
    on = int(w["on"][:2]) * 60 + int(w["on"][3:])
    return off <= now_min < on if off <= on else (now_min >= off or now_min < on)


MANUAL_OFF = "/run/eo1-manual-off"   # the owner switched the screen off by hand: the schedule's morning leaves it off


def manual_screen(on):
    """The screen switched by the owner (control page, live remote, the EO1's button). Off by hand while it was on
    stays off past the next scheduled morning; on by hand lifts that and temporarily snoozes dark-room sleep."""
    try:
        os.remove(DARK_SLEEP)
    except OSError:
        pass
    DARK_STATE["dark_since"] = None
    DARK_STATE["bright_since"] = None
    if on:
        try:
            os.remove(MANUAL_OFF)
        except OSError:
            pass
        DARK_STATE["snooze_until"] = time.monotonic() + max(float(DARK_CFG.get("delay", 180)), 600.0)
    elif screen_is_on():
        open(MANUAL_OFF, "w").close()
    screen(on)


def schedule_thread():
    """The screen's own on/off times (no server needed). Acts only when a window starts or ends, so a hand on
    the screen button in between is respected until the next change, and a screen switched off by hand stays
    off when a window ends (until it is switched on again). Waits for a believable clock."""
    last = None
    while True:
        SCHEDULE_WAKE.wait(20)
        SCHEDULE_WAKE.clear()
        if time.localtime().tm_year < 2025:
            continue
        try:
            sch = load_settings().get("schedule", {})
            t = time.localtime()
            now_min = t.tm_hour * 60 + t.tm_min
            off = bool(sch.get("enabled")) and any(in_window(now_min, w) for w in sch.get("windows", []))
            if off != last:
                if off:
                    try:
                        os.remove(DARK_SLEEP)
                    except OSError:
                        pass
                if (last is not None or off) and (off or not os.path.exists(MANUAL_OFF)):
                    screen(not off)                   # at start only a dark window acts (the EO1 starts on)
                last = off
        except Exception:  # noqa: BLE001 - a bad window in a hand-edited settings.json must not stop the schedule
            pass


def night_thread():
    """Apply the night cap when the evening starts and lift it in the morning (checked every minute)."""
    last = None
    while True:
        cap = night_cap()
        if cap != last and screen_is_on() and not AUTO["on"]:
            set_brightness(STATE["brightness"] or 255)
            last = cap
        time.sleep(60)


OFF_MODE = "/run/eo1-off-mode"      # "sleep" (backlight off, default) or "dim" (lowest level)
DIMMED = "/run/eo1-dimmed"          # exists while the screen is "off" in dim mode


def off_mode():
    try:
        return open(OFF_MODE).read().strip() or "sleep"
    except OSError:
        return "sleep"


def screen(on):
    """Serialised: the buttons, the server and the app may switch at the same moment."""
    if not on:
        SPLASH_NOW.set()
    with SCREEN_LOCK:
        dim = not on and off_mode() == "dim"
        for b in backlights():
            _write(os.path.join(b, "bl_power"), 0 if on or dim else 4)
        if on:
            try:
                os.unlink(DIMMED)
            except OSError:
                pass
            set_brightness(STATE["brightness"] or 200)
        elif dim:
            open(DIMMED, "w").close()
            write_level(1)
        else:
            write_level(0)
    pid = native_player()                       # the player pauses its slideshow while the screen is off
    if pid:
        try:
            os.kill(pid, signal.SIGUSR1)
        except OSError:
            pass


def screen_is_on():
    """The truth is the backlight itself (bl_power 0 = on), not a variable that a restart would reset; a
    dimmed screen (screenOffMode dim) counts as off."""
    if os.path.exists(DIMMED):
        return False
    for b in backlights():
        try:
            return open(os.path.join(b, "bl_power")).read().strip() == "0"
        except OSError:
            continue
    return True


def current_brightness():
    for b in backlights():
        try:
            mx = int(open(os.path.join(b, "max_brightness")).read())
            cur = int(open(os.path.join(b, "brightness")).read())
            return round(cur * 255 / max(1, mx))
        except (OSError, ValueError):
            continue
    return None


# ------------------------------------------------------------------ Chromium DevTools
PLAYER_STATUS = "/run/eo1-player.json"


def native_player():
    """The native player (eo1-player) is running: its main PID from systemd (not the pid file: after a stop the
    number can belong to another process, and SIGUSR1 kills most processes)."""
    if not os.path.exists("/run/eo1-player-native"):
        return None
    try:
        out = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", "eo1-player"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        pid = int(out or 0)
        return pid or None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def player_status():
    try:
        return json.load(open(PLAYER_STATUS))
    except (OSError, ValueError):
        return {}


def devtools_page():
    """The frame page target: boot.html hosts the server's frame page in an iframe (so the last picture stays
    until the first one has faded in), hence the iframe target whose URL is the server's /frame wins; else the
    top page (boot.html itself before the server answered)."""
    try:
        with urllib.request.urlopen(DEVTOOLS + "/json", timeout=2) as r:
            targets = json.load(r)
    except Exception:  # noqa
        return None
    server = conf().get("server", "")
    for t in targets:
        if t.get("type") in ("page", "iframe") and server and t.get("url", "").startswith(server.split("/frame")[0]):
            return t
    for t in targets:
        if t.get("type") == "page":
            return t
    return None


def devtools(method, params=None):
    import websocket  # python3-websocket
    page = devtools_page()
    if not page:
        raise RuntimeError("browser not running")
    # Chromium >= 111 rejects DevTools WebSockets that carry an Origin header unless --remote-allow-origins is set
    ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=5, suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                return msg
    finally:
        ws.close()


def js(expr):
    return devtools("Runtime.evaluate", {"expression": expr})


# ------------------------------------------------------------------ screenshot
def kiosk_env():
    try:
        uid = int(subprocess.run(["id", "-u", KIOSK_USER], capture_output=True, text=True).stdout.strip())
    except ValueError:
        uid = 1000
    rt = f"/run/user/{uid}"
    sock = "wayland-0"
    try:
        for n in os.listdir(rt):
            if n.startswith("wayland-") and not n.endswith(".lock"):
                sock = n
                break
    except OSError:
        pass
    return {"XDG_RUNTIME_DIR": rt, "WAYLAND_DISPLAY": sock}


def screenshot_png():
    env = kiosk_env()
    cmd = ["runuser", "-u", KIOSK_USER, "--", "env", f"XDG_RUNTIME_DIR={env['XDG_RUNTIME_DIR']}",
           f"WAYLAND_DISPLAY={env['WAYLAND_DISPLAY']}", "grim", "-"]
    r = subprocess.run(cmd, capture_output=True, timeout=20)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError("grim failed: " + r.stderr.decode(errors="replace")[:200])
    return r.stdout


def panel_shot(w, quality, jpeg, c):
    """Real screenshot of the panel via eo1-grab (debian/build/eo1-grab.c): the scanned-out framebuffer as a
    small RGB copy, turned to the viewer's orientation. w = width of the result (viewer side)."""
    from PIL import Image
    rot = effective_rotate(c)
    full_w = 1080 if rot in (90, 270) else 1920
    w = max(32, min(full_w, w))
    scale = max(1, min(8, full_w // w))
    path = "/run/eo1-shot-%d" % threading.get_ident()    # the control page and the live remote overlap
    r = subprocess.run(["/usr/local/bin/eo1-grab", path, "1", "0", str(scale)], capture_output=True, timeout=20)
    if r.returncode != 0:
        raise RuntimeError("eo1-grab failed")
    try:
        blob = open(path + "-000.grab", "rb").read()
    finally:
        try:
            os.unlink(path + "-000.grab")
        except OSError:
            pass
    nl = blob.index(b"\n")
    head = blob[:nl].decode().split()
    if head[1] != "RGB3":                       # scale 1: raw formats are not converted here
        raise RuntimeError("unexpected grab format " + head[1])
    gw, gh, pitch = int(head[2]), int(head[3]), int(head[4])
    im = Image.frombytes("RGB", (gw, gh), blob[nl + 1:nl + 1 + gh * pitch], "raw", "RGB", pitch)
    if rot:
        im = im.rotate(rot, expand=True)
    im = im.resize((w, max(1, round(im.height * w / im.width))))
    buf = io.BytesIO()
    if jpeg:
        im.save(buf, "JPEG", quality=max(10, min(95, quality)), optimize=True, progressive=True)
    else:
        im.save(buf, "PNG")
    return buf.getvalue()


# ------------------------------------------------------------------ Wi-Fi (NetworkManager)
def nm(*args, timeout=20):
    return sh(["nmcli", "-t", *args], timeout=timeout)


_WIFI_CACHE = {"at": 0.0, "val": None}
_WIFI_LOCK = threading.Lock()
_NTP_CACHE = {"at": 0.0, "val": False}
_NTP_LOCK = threading.Lock()


def wifi_status(fresh=False):
    now = time.monotonic()
    with _WIFI_LOCK:
        if not fresh and _WIFI_CACHE["val"] is not None and now - _WIFI_CACHE["at"] < 5.0:
            return dict(_WIFI_CACHE["val"])
    if not eo1wifi.nm_mode():
        res = eo1wifi.status()
    else:
        _, out, _ = nm("-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi")
        ssid, sig = None, None
        for line in out.splitlines():
            p = line.split(":")
            if len(p) >= 3 and p[0] == "yes":
                ssid, sig = p[1], p[2]
        _, ipout, _ = sh("ip -4 -o addr show")
        ips = [l.split()[3].split("/")[0] for l in ipout.splitlines() if " lo " not in l]
        res = {"connected": ssid is not None, "ssid": ssid, "signal": int(sig) if sig and sig.isdigit() else None,
               "ip": ips[0] if ips else None}
    with _WIFI_LOCK:
        _WIFI_CACHE["at"] = time.monotonic()
        _WIFI_CACHE["val"] = dict(res)
    return res


def ntp_synced(fresh=False):
    now = time.monotonic()
    with _NTP_LOCK:
        if not fresh and _NTP_CACHE["at"] and now - _NTP_CACHE["at"] < 30.0:
            return _NTP_CACHE["val"]
    try:
        synced = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                capture_output=True, text=True, timeout=5).stdout.strip() == "yes"
    except Exception:  # noqa: BLE001
        synced = False
    with _NTP_LOCK:
        _NTP_CACHE["at"] = time.monotonic()
        _NTP_CACHE["val"] = synced
    return synced


_SRV_REACH_CACHE = {"url": "", "at": 0.0, "val": False}
_SRV_REACH_LOCK = threading.Lock()
SERVER_REACH_TTL = 5.0


def server_reachable(url, fresh=False):
    if not url:                                  # no server configured
        return False
    now = time.monotonic()
    with _SRV_REACH_LOCK:
        if not fresh and _SRV_REACH_CACHE["url"] == url and _SRV_REACH_CACHE["at"] and now - _SRV_REACH_CACHE["at"] < SERVER_REACH_TTL:
            return _SRV_REACH_CACHE["val"]
    try:
        p = urllib.parse.urlparse(url)
        with urllib.request.urlopen(f"{p.scheme}://{p.netloc}/healthz", timeout=3) as r:
            ok = r.status == 200
    except Exception:  # noqa
        ok = False
    with _SRV_REACH_LOCK:
        _SRV_REACH_CACHE.update(url=url, at=time.monotonic(), val=ok)
    return ok


def _compressible(ctype):
    mt = (ctype or "").split(";", 1)[0].strip().lower()
    return mt in ("application/json", "image/svg+xml", "application/manifest+json", "font/ttf") or mt.startswith("text/")


def _accepts_gzip(headers):
    ae = headers.get("Accept-Encoding", "") if headers else ""
    if not ae:
        return False
    for part in ae.split(","):
        tok = part.strip().lower()
        if not tok:
            continue
        segs = [s.strip() for s in tok.split(";")]
        if segs[0] == "gzip":
            for p in segs[1:]:
                if p.startswith("q="):
                    try:
                        if float(p[2:]) <= 0.0:
                            return False
                    except ValueError:
                        pass
            return True
    return False


def _fmt_etag(etag):
    e = str(etag).strip()
    if e.startswith(('"', 'W/"')):
        return e
    return f'"{e}"'


def _strip_etag(tag):
    t = tag.strip()
    if t.startswith("W/"):
        t = t[2:].strip()
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        t = t[1:-1]
    return t


def _etag_matches(if_none_match, etag):
    if not if_none_match or not etag:
        return False
    target = _strip_etag(str(etag))
    for part in if_none_match.split(","):
        p = part.strip()
        if not p:
            continue
        if p == "*" or _strip_etag(p) == target:
            return True
    return False


def _load_static(path, ctype):
    st = os.stat(path)
    ckey = (path, st.st_mtime_ns, st.st_size)
    with _STATIC_LOCK:
        hit = _STATIC_CACHE.get(ckey)
        if hit is not None:
            _STATIC_CACHE.move_to_end(ckey)
            return hit
    with open(path, "rb") as f:
        raw = f.read()
    etag = hashlib.sha1(raw).hexdigest()[:16]
    gz = None
    if _compressible(ctype) and len(raw) >= 512:
        c = gzip.compress(raw, compresslevel=6)
        if len(c) < len(raw):
            gz = c
    ent = {"raw": raw, "gz": gz, "etag": etag}
    with _STATIC_LOCK:
        _STATIC_CACHE[ckey] = ent
        _STATIC_CACHE.move_to_end(ckey)
        while len(_STATIC_CACHE) > STATIC_CACHE_MAX:
            _STATIC_CACHE.popitem(last=False)
    return ent


# ------------------------------------------------------------------ HTTP
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "eo1-agent"
    timeout = 15          # a half-open connection must not hold a handler thread forever

    def log_message(self, fmt, *a):  # quiet; journald keeps errors only
        pass

    def _not_modified(self, etag, cache, ctype):
        hdrs = getattr(self, "headers", None)
        if not etag or not hdrs or not _etag_matches(hdrs.get("If-None-Match", ""), etag):
            return False
        self.send_response(304)
        self.send_header("ETag", _fmt_etag(etag))
        if cache:
            self.send_header("Cache-Control", cache)
        if _compressible(ctype):
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", "0")
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        else:
            if getattr(self, "request_version", "HTTP/1.1") == "HTTP/1.0":
                self.send_header("Connection", "keep-alive")
            self.send_header("Keep-Alive", f"timeout={self.timeout}")
        self.end_headers()
        return True

    def _reply_static(self, path, ctype, cache):
        ent = _load_static(path, ctype)
        return self.reply(200, "", ctype=ctype, body=ent["raw"], cache=cache, etag=ent["etag"], gz_body=ent["gz"])

    def reply(self, code, text, extra=None, ctype="application/json", body=None, cache="no-store", etag=None, gz_body=None):
        if code == 200 and etag and self._not_modified(etag, cache, ctype):
            return
        if body is None:
            o = dict(extra or {})
            o["status"] = "OK" if code == 200 else "Error"
            o["statustext"] = text
            body = json.dumps(o).encode()
        raw_len = len(body)
        use_gzip = False
        hdrs = getattr(self, "headers", None)
        comp = _compressible(ctype)
        if code == 200 and comp and raw_len >= 512 and _accepts_gzip(hdrs):
            gz = gz_body if gz_body is not None else gzip.compress(body, compresslevel=6)
            if len(gz) < raw_len:
                body = gz
                use_gzip = True
        if code >= 400:
            self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", cache)
        if etag:
            self.send_header("ETag", _fmt_etag(etag))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        if code == 200 and comp and (use_gzip or raw_len >= 512):
            self.send_header("Vary", "Accept-Encoding")
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        else:
            if getattr(self, "request_version", "HTTP/1.1") == "HTTP/1.0":
                self.send_header("Connection", "keep-alive")
            self.send_header("Keep-Alive", f"timeout={self.timeout}")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_OPTIONS(self):
        self.reply(204, "", body=b"")

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            return self.reply(400, "Invalid Content-Length")
        u = urllib.parse.urlparse(self.path)
        m = re.fullmatch(r"/pair/(\d{4})", u.path)
        if m:                                     # a computer sends its public key with the one-time code
            if n > 8192:
                self.close_connection = True
            body = self.rfile.read(n).decode(errors="replace") if 0 < n <= 8192 else ""
            if not pairing.check(m.group(1), use=True):
                return self.reply(403, "That code is not valid (any more): start again on the control page")
            ok, msg = pairing.add(body)
            return self.reply(200 if ok else 400, msg)
        if u.path == "/upload":                   # a picture or short H.264 MP4 video from phone / Mac
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
            c = conf()
            if c.get("token") and not hmac.compare_digest(q.get("token", ""), c["token"]):
                return self.reply(403, "Invalid token")
            if not 0 < n <= 60_000_000:
                return self.reply(413, "file too large (60 MB max)")
            body = self.rfile.read(n)
            ctype = self.headers.get("Content-Type", "")
            poster = None
            name = q.get("name", "")
            if "multipart/form-data" in ctype.lower():
                fields, files = _parse_multipart(ctype, body)
                for fk, fv in fields.items():
                    if fk not in q:
                        q[fk] = fv
                data = None
                for field, fname, _, fdata in files:
                    if field == "poster":
                        poster = fdata
                    elif data is None:
                        data = fdata
                        if not name and fname:
                            name = fname
                if not data:
                    return self.reply(400, "no file in upload")
            else:
                data = body
            focal = (q["fx"], q["fy"]) if ("fx" in q and "fy" in q) else None
            try:
                e = save_upload(
                    data, name,
                    album=q.get("album", ""),
                    artist=q.get("artist", ""),
                    fit=q.get("fit", "auto"),
                    title=q.get("title", ""),
                    date=q.get("date", ""),
                    focal=focal,
                    poster=poster,
                )
                end_welcome()
                return self.reply(200, "Saved: " + e["title"], {"upload": e})
            except Exception as ex:  # noqa - not a picture, storage missing
                return self.reply(400, "Could not save the picture: %s" % ex)
        if u.path == "/share":                    # Android PWA Web Share Target (Share -> EO1)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
            c = conf()
            if not 0 < n <= 60_000_000:
                return self.reply(413, "share too large (60 MB max)")
            body = self.rfile.read(n)
            ctype = self.headers.get("Content-Type", "")
            fields, files = _parse_multipart(ctype, body)
            tok = q.get("token") or fields.get("token") or self.headers.get("X-EO1-Token") or ""
            if not tok:
                raw_cookie = self.headers.get("Cookie", "")
                for part in raw_cookie.split(";"):
                    if "=" in part:
                        ck, cv = part.strip().split("=", 1)
                        if ck == "eo1_token":
                            tok = urllib.parse.unquote(cv)
                            break
            if c.get("token") and not hmac.compare_digest(tok, c["token"]):
                return self.reply(403, "Invalid token")
            saved = []
            alb = _clean_text(fields.get("album", ""), 60)
            title_hint = _clean_text(fields.get("title", ""), 80)
            for idx, (_, fname, _, fdata) in enumerate(files):
                if not fdata:
                    continue
                try:
                    e = save_upload(fdata, fname or ("shared-%d.jpg" % (idx + 1)),
                                    album=alb, title=title_hint if len(files) == 1 else "")
                    saved.append(e)
                except Exception:  # noqa: BLE001 - skip unsupported files in multi-share
                    pass
            if not saved:
                return self.reply(400, "No supported pictures in share")
            end_welcome()
            if "application/json" in (self.headers.get("Accept") or "").lower():
                return self.reply(200, "Added %d" % len(saved), {"count": len(saved), "uploads": saved})
            self.send_response(303)
            self.send_header("Location", "/?shared=%d" % len(saved))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if u.path == "/restore":                  # restore settings, hidden list, and uploads from a backup .tar.gz
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
            c = conf()
            if c.get("token") and not hmac.compare_digest(q.get("token", ""), c["token"]):
                return self.reply(403, "Invalid token")
            if not 0 < n <= 512 * 1024 * 1024:
                self.close_connection = True
                return self.reply(413, "backup too large (512 MB max)")
            stage_dir = os.path.dirname(SETTINGS) or "/tmp"
            os.makedirs(stage_dir, exist_ok=True)
            stage_path = os.path.join(stage_dir, ".restore-%d.tar.gz.tmp" % int(time.time() * 1000))
            try:
                rem = n
                with open(stage_path, "wb") as sf:
                    while rem > 0:
                        chunk = self.rfile.read(min(65536, rem))
                        if not chunk:
                            break
                        sf.write(chunk)
                        rem -= len(chunk)
                if rem != 0:
                    return self.reply(400, "incomplete backup upload")
                res = restore_backup_tar(stage_path)
                WEATHER_NOW.set()
                player_local_cmd("refresh")
                parts = []
                if res["settings"]:
                    parts.append("settings")
                if res["uploads"]:
                    parts.append("%d %s" % (res["uploads"], "picture" if res["uploads"] == 1 else "pictures"))
                if res["hidden"]:
                    parts.append("hidden list")
                return self.reply(200, "Restored " + (", ".join(parts) or "backup"), {"restored": res})
            except Exception as ex:  # noqa: BLE001
                return self.reply(400, "Could not restore backup: %s" % ex)
            finally:
                try:
                    os.unlink(stage_path)
                except OSError:
                    pass
        if n >= 65536:
            self.close_connection = True
        form = urllib.parse.parse_qs(self.rfile.read(n).decode(errors="replace"), keep_blank_values=True) if 0 < n < 65536 else {}
        self.handle_cmd({k: v[0] for k, v in form.items()})

    def do_GET(self):
        self.handle_cmd({})

    def handle_cmd(self, extra):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
        q.update(extra)
        c = conf()
        cmd = q.get("cmd", "")
        if u.path == "/bootstatus":   # local boot page, no token (read-only)
            w = wifi_status()
            return self.reply(200, "boot", {"wifi": w, "server": c["server"], "serverOk": server_reachable(c["server"]),
                                            "hostname": socket.gethostname(), "version": VERSION})
        m = re.fullmatch(r"/(\d{4})", u.path)
        if m:                                     # the one-command setup script for a computer
            ua = self.headers.get("User-Agent", "")
            ps = "PowerShell" in ua or "Windows" in ua
            if not pairing.check(m.group(1)):
                # 200 with a message: an HTTP error looks like a crash in PowerShell
                return self.reply(200, "", ctype="text/plain; charset=utf-8", body=pairing.invalid_script(ps).encode())
            return self.reply(200, "", ctype="text/plain; charset=utf-8",
                              body=pairing.script(m.group(1), wifi_status(fresh=True).get("ip") or "", ps).encode())
        m = re.fullmatch(r"/pair/(\d{4})/info", u.path)
        if m:                                     # the /pc page checks the code and shows the commands
            if not pairing.check(m.group(1)):
                return self.reply(403, "That code is not valid (any more)")
            return self.reply(200, "ok", {"commands": pairing.commands(m.group(1), wifi_status(fresh=True).get("ip") or "")})
        if not cmd and (u.path == "/pc" or (u.path == "/" and self.server.server_port == 80)):   # plain eo1.local too
            try:
                return self._reply_static(PC_PAGE, "text/html; charset=utf-8", "no-cache")
            except OSError:
                pass
        if u.path in PAGE_FILES:
            path, ctype = PAGE_FILES[u.path]
            cache = "no-cache" if u.path == "/sw.js" else "public, max-age=604800, immutable"
            try:
                return self._reply_static(path, ctype, cache)
            except OSError:
                return self.reply(404, "Not found")
        if u.path.startswith("/fonts/preview/"):  # tiny subsetted fonts for control.html's 3 font-picker buttons
            name = u.path[len("/fonts/preview/"):]
            if name in PREVIEW_FONTS:
                p = os.path.join(FONT_DIR, name)
                if not os.path.isfile(p):
                    p = os.path.join(FONT_DIR, name[len("preview-"):])
                try:
                    return self._reply_static(p, "font/ttf", "public, max-age=604800, immutable")
                except OSError:
                    pass
            return self.reply(404, "No such font")
        if u.path.startswith("/fonts/"):         # the title fonts, so the control page shows each in its own face
            name = u.path[len("/fonts/"):]
            if name in FULL_FONTS:
                try:
                    return self._reply_static(os.path.join(FONT_DIR, name), "font/ttf", "public, max-age=604800, immutable")
                except OSError:
                    pass
            return self.reply(404, "No such font")
        if not cmd and u.path == "/setup":         # the setup Wi-Fi's page (commands need the token)
            try:
                return self._reply_static(SETUP_PAGE, "text/html; charset=utf-8", "no-cache")
            except OSError:
                pass
        if not cmd and u.path in ("/", "/control"):   # the frame's own control page (commands need the token)
            try:
                dismiss_qr()
                return self._reply_static(CONTROL_PAGE, "text/html; charset=utf-8", "no-cache")
            except OSError:
                pass
        if not cmd:
            return self.reply(200, f"EO1 agent {VERSION} - use ?cmd=...&token=...")
        if c.get("token") and not hmac.compare_digest(q.get("token", ""), c["token"]):
            return self.reply(403, "Invalid token")
        if cmd in WELCOME_ENDS:
            end_welcome()
        if cmd in ("next", "prev"):
            dismiss_qr()
        try:
            return self.run(cmd, q, c)
        except Exception as e:  # noqa
            return self.reply(500, f"Error: {e}")

    def run(self, cmd, q, c):
        if cmd == "version":
            return self.reply(200, f"{VERSION}", {"package": "eo1-agent", "versionName": VERSION, "versionCode": 0, "os": "debian"})
        if cmd in ("deviceInfo", "info"):
            try:
                w = wifi_status()
            except Exception:  # noqa - info must answer even when nmcli is slow
                w = {"ssid": None, "signal": None, "ip": None}
            try:
                page = devtools_page()
            except Exception:  # noqa - or when Chromium is busy/restarting
                page = None
            if not page and native_player():
                ps = player_status()
                page = {"url": c["server"] + "#native:" + str(ps.get("id", "")), "native": ps}
            return self.reply(200, "info", {
                "app": "eo1-agent", "os": "debian", "version": VERSION, "screenOn": screen_is_on(),
                "lux": AUTO["lux"], "autoBrightness": AUTO["on"], "autoBrightnessCurve": AUTO["curve"],
                "brightness": current_brightness(), "backlights": [os.path.basename(b) for b in backlights()],
                "backlightWritable": bool(backlights()), "wifiSsid": w["ssid"], "wifiSignal": w["signal"], "ip": w["ip"],
                "pageUrl": page.get("url") if page else None, "pageHello": bool(page),
                "uptime": round(float(open("/proc/uptime").read().split()[0])), "hostname": socket.gethostname()})
        if cmd == "screenOn":
            manual_screen(True)
            return self.reply(200, "Screen on")
        if cmd == "screenOff":
            manual_screen(False)
            return self.reply(200, "Screen off")
        if cmd == "setBrightness":
            if AUTO["on"]:                        # a hand on the slider means: no automatic level now
                AUTO["on"] = False
                auto_save()
            done = set_brightness(int(q.get("value", "128")))
            return self.reply(200, f"Brightness {q.get('value')} ({', '.join(done) or 'no backlight'})")
        if cmd in ("next", "prev"):
            srv = (c.get("server") or "").strip()
            if c.get("source") == "github" or not srv:
                player_local_cmd(cmd)             # the frame's own slideshow: no server involved
                return self.reply(200, cmd.capitalize())
            # With a server the server owns the playlist: POST directly (skipping /healthz pre-flight),
            # falling back to the local slideshow if the server is unreachable.
            try:
                base = srv.split("/frame")[0]
                req = urllib.request.Request(f"{base}/api/now/{cmd}", data=b"", method="POST")
                with urllib.request.urlopen(req, timeout=4) as r:
                    r.read()
                pid = native_player()
                if pid:
                    os.kill(pid, signal.SIGUSR1)
                return self.reply(200, cmd.capitalize())
            except Exception:  # noqa: BLE001
                player_local_cmd(cmd)
                return self.reply(200, cmd.capitalize())
        if cmd == "status":
            ps = player_status() or {}
            settings = load_settings()
            try:
                gal = os.path.join("/media/eo1gallery", open("/media/eo1gallery/active").read().strip())
                n_gal = len(json.load(open(os.path.join(gal, "manifest.json"))).get("items", []))
            except (OSError, ValueError):
                n_gal = 0
            ntp = ntp_synced()
            ups = uploads_index()
            hid = hidden_list()
            albs = albums_info()
            rev = hashlib.sha1(json.dumps([ups, hid, albs], sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:12]
            unchanged = bool(q.get("sinceRev") and q.get("sinceRev") == rev)
            payload = {
                "rev": rev,
                "showing": ps, "screenOn": screen_is_on(), "brightness": current_brightness(),
                "wanted": STATE["brightness"], "nightCap": night_cap(), "auto": AUTO["on"],
                "autoCurve": AUTO["curve"], "lux": AUTO["lux"],
                "autoMin": AUTO["min"], "autoMax": AUTO["max"], "autoOffset": AUTO["offset"],
                "schedule": settings.get("schedule", {"enabled": False, "windows": []}),
                "interval": settings.get("interval", 0), "offMode": off_mode(), "source": c.get("source", "auto"), "serverSet": bool(c.get("server")),
                "githubRepo": c.get("github_repo", ""), "galleryItems": n_gal,
                "immich": {"url": c.get("immich_url", ""), "albums": len([a for a in c.get("immich_albums", "").split(",") if a]),
                           "albumIds": [a for a in c.get("immich_albums", "").split(",") if a],
                           "key": os.path.exists(IMMICH_KEY)},
                "titles": bool(settings.get("titles")),
                "titleFont": settings.get("font", "sans"),
                "titleStyle": settings.get("titleStyle", "caption"),
                "clock": settings.get("clock", "off"),
                "clock24h": bool(settings.get("clock24h")),
                "clockDate": bool(settings.get("clockDate")),
                "nightShift": settings.get("nightShift") or {"mode": "off", "strength": "warm", "start": "20:00", "end": "07:00", "lux": 25},
                "weather": dict(settings.get("weather") or {"enabled": False, "unit": "f", "place": ""},
                                current=read_weather_cache()),
                "edges": settings.get("edges", "blur"),
                "rotate": effective_rotate(c),
                "pinned": bool(settings.get("pinned")),
                "transition": settings.get("transition"),
                "darkSleep": {
                    "enabled": DARK_CFG["enabled"],
                    "lux": DARK_CFG["lux"],
                    "delay": DARK_CFG["delay"],
                    "sleeping": os.path.exists(DARK_SLEEP),
                },
                "shuffle": settings.get("shuffle"),
                "remote": ts_status(),
                "liveRemote": {k: v for k, v in ntfyremote.info().items() if k != "link"},
                "wifi": wifi_status(), "time": int(time.time() * 1000), "ntp": ntp, "version": VERSION,
                "uptime": round(float(open("/proc/uptime").read().split()[0])), "temp": cpu_temp(),
                "setupAp": os.path.exists("/run/eo1-setup-ap.json"), "storage": gallery_space(),
                "fromStick": "eo1root=" not in open("/proc/cmdline").read(),
                "otherFrame": "eo1root=" not in open("/proc/cmdline").read() and os.path.exists("/run/eo1-other-frame"),
                "installPossible": (
                    "eo1root=" not in open("/proc/cmdline").read()
                    and emmc_installable()
                    and not settings.get("hideInstall")
                    and conf().get("hide_install", "").lower() not in ("1", "true", "yes", "on")
                ),
                "install": read_install(),
                "trial": os.path.exists(STICK + "/trial/pending"),   # an update is still on trial (eo1-trial)
                "hostname": socket.gethostname(),
            }
            if unchanged:
                payload["unchanged"] = True
            else:
                payload["uploads"] = ups
                payload["hidden"] = hid
                payload.update(albs)
            return self.reply(200, "status", payload)
        if cmd == "rotate":                      # live frame orientation: 0, 90, 180, or 270
            try:
                rot = int(q.get("value", "90")) % 360
            except ValueError:
                return self.reply(400, "value: 0, 90, 180 or 270")
            if rot not in (0, 90, 180, 270):
                return self.reply(400, "value: 0, 90, 180 or 270")
            settings_set(rotate=rot)
            player_local_cmd("refresh")
            SPLASH_NOW.set()
            labels = {90: "Portrait", 270: "Portrait (flipped)", 0: "Landscape", 180: "Landscape (flipped)"}
            return self.reply(200, "Orientation: " + labels[rot], {"rotate": rot})
        if cmd == "uploadThumb":                 # small preview for the control page
            from PIL import Image
            uid = q.get("id", "")
            if not uid.isdigit():
                return self.reply(400, "id")
            tpath = os.path.join(UPLOADS, uid + ".jpg")
            try:
                st = os.stat(tpath)
            except OSError:
                return self.reply(404, "no such picture")
            etag = hashlib.sha1(f"thumb:{uid}:{st.st_mtime_ns}:{st.st_size}".encode()).hexdigest()[:16]
            cache = "private, max-age=31536000, immutable"
            if self._not_modified(etag, cache, "image/jpeg"):
                return
            with Image.open(tpath) as im:
                im.draft("RGB", (480, 854))
                im.thumbnail((240, 427))
                if im.mode != "RGB":
                    im = im.convert("RGB")
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=75, optimize=True, progressive=True)
            return self.reply(200, "", ctype="image/jpeg", body=buf.getvalue(), cache=cache, etag=etag)
        if cmd == "updateUpload":                # edit title, artist, date, album, fit, or focal point on an upload
            uid = q.get("id", "")
            if not uid.isdigit():
                return self.reply(400, "id")
            with UPLOADS_LOCK:
                items = uploads_index()
                found = None
                for e in items:
                    if e.get("id") == uid:
                        found = e
                        break
                if not found:
                    return self.reply(404, "no such picture")
                if "title" in q:
                    t = _clean_text(q["title"], 80)
                    if t:
                        found["title"] = t
                if "artist" in q:
                    a = _clean_text(q["artist"], 80)
                    if a:
                        found["artist"] = a
                    else:
                        found.pop("artist", None)
                if "date" in q:
                    dt = _clean_text(q["date"], 40)
                    if dt:
                        found["date"] = dt
                    else:
                        found.pop("date", None)
                if "album" in q:
                    alb = _clean_text(q["album"], 60)
                    if alb and alb != PHONE_ALBUM:
                        found["album"] = alb
                    else:
                        found.pop("album", None)
                if "fit" in q:
                    ft = _clean_fit(q["fit"])
                    if ft != "auto":
                        found["fit"] = ft
                    else:
                        found.pop("fit", None)
                if q.get("resetFocal") in ("1", "true", "yes"):
                    found.pop("focal", None)
                elif "fx" in q and "fy" in q:
                    fc = _clean_focal(q["fx"], q["fy"])
                    if fc:
                        found["focal"] = fc
                    else:
                        found.pop("focal", None)
                uploads_save(items)
            player_local_cmd("refresh")
            return self.reply(200, "Saved: " + found.get("title", ""), {"upload": found})
        if cmd == "renameAlbum":                 # rename a custom uploaded album across all its photos
            old_alb = _clean_text(q.get("old", ""), 60)
            new_alb = _clean_text(q.get("new", ""), 60)
            if not old_alb or old_alb == PHONE_ALBUM:
                return self.reply(400, "cannot rename the default album")
            if not new_alb:
                return self.reply(400, "new album name required")
            n = rename_upload_album(old_alb, new_alb)
            if not n:
                return self.reply(404, "no pictures in that album")
            player_local_cmd("refresh")
            return self.reply(200, 'Renamed "%s" to "%s"' % (old_alb, new_alb), {"count": n, "album": new_alb})
        if cmd == "reorderUploads":              # manual display order for uploaded photos (used when Shuffle is off)
            try:
                order = json.loads(q.get("order", "[]"))
                if not isinstance(order, list) or len(order) > 1000:
                    raise ValueError
            except ValueError:
                return self.reply(400, "order: JSON array of picture ids")
            if not reorder_uploads(order):
                return self.reply(400, "need at least 2 matching pictures to reorder")
            player_local_cmd("refresh")
            return self.reply(200, "Order saved")
        if cmd == "bulkUploads":                 # multi-select move to album, change fit, or delete uploaded photos
            action = q.get("action", "")
            if action not in ("move", "fit", "delete"):
                return self.reply(400, "action: move, fit or delete")
            try:
                ids = json.loads(q.get("ids", "[]"))
                if not isinstance(ids, list) or len(ids) > 500:
                    raise ValueError
            except ValueError:
                return self.reply(400, "ids: JSON array of picture ids")
            album = q.get("album", "")
            fit = q.get("fit", "auto")
            n = bulk_uploads(ids, action, album=album, fit=fit)
            if not n:
                return self.reply(404, "no matching pictures")
            player_local_cmd("refresh")
            noun = "picture" if n == 1 else "pictures"
            if action == "move":
                dest = _clean_text(album, 60) or PHONE_ALBUM
                msg = "Moved %d %s to %s" % (n, noun, dest)
            elif action == "fit":
                msg = "Updated framing for %d %s" % (n, noun)
            else:
                msg = "Deleted %d %s" % (n, noun)
            return self.reply(200, msg, {"count": n})
        if cmd == "pin":                         # freeze/unfreeze the slideshow on the current picture
            v = q.get("value", "toggle").lower()
            with SETTINGS_LOCK:
                cur = load_settings()
                if v == "toggle":
                    pinned = not bool(cur.get("pinned"))
                else:
                    pinned = v in ("on", "1", "true", "yes")
                cur["pinned"] = pinned
                save_settings(cur)
            player_local_cmd("refresh")
            return self.reply(200, "Holding this picture" if pinned else "Slideshow resumed", {"pinned": pinned})
        if cmd == "transition":                  # cross-fade speed in seconds ("auto" = gallery default)
            v = q.get("value", "auto").strip().lower()
            with SETTINGS_LOCK:
                cur = load_settings()
                if v in ("", "auto", "default"):
                    cur.pop("transition", None)
                    msg = "Transition: gallery default"
                else:
                    try:
                        sec = max(0.0, min(5.0, round(float(v), 2)))
                    except ValueError:
                        return self.reply(400, "value: seconds (0-5) or auto")
                    cur["transition"] = sec
                    msg = "Transition: instant" if sec == 0 else "Transition: %.1f s" % sec
                save_settings(cur)
            return self.reply(200, msg, {"transition": cur.get("transition")})
        if cmd == "darkSleep":                   # auto-sleep when the room is dark (APDS9300 light sensor)
            if "enabled" in q:
                DARK_CFG["enabled"] = q["enabled"].lower() in ("on", "1", "true", "yes")
            if q.get("lux") not in (None, ""):
                try:
                    DARK_CFG["lux"] = max(0.5, min(20.0, round(float(q["lux"]), 1)))
                except ValueError:
                    return self.reply(400, "lux must be a number")
            if q.get("delay") not in (None, ""):
                try:
                    DARK_CFG["delay"] = max(30, min(1800, int(float(q["delay"]))))
                except ValueError:
                    return self.reply(400, "delay must be seconds")
            DARK_STATE["dark_since"] = None
            DARK_STATE["bright_since"] = None
            DARK_STATE["snooze_until"] = 0.0
            settings_set(darkSleep=dict(DARK_CFG))
            return self.reply(200, "Dark room sleep %s (≤ %.1f lx for %d min)" % (
                "on" if DARK_CFG["enabled"] else "off", DARK_CFG["lux"], max(1, round(DARK_CFG["delay"] / 60))),
                {"darkSleep": dict(DARK_CFG, sleeping=os.path.exists(DARK_SLEEP))})
        if cmd == "itemFit":                     # per-item Fit/Fill override for gallery or uploaded pictures
            iid = q.get("id", "")
            ft = _clean_fit(q.get("fit", "auto"))
            if not iid.startswith("local-"):
                return self.reply(400, "id: local-...")
            with SETTINGS_LOCK:
                cur = load_settings()
                m = dict(cur.get("itemFit") or {})
                if ft == "auto":
                    m.pop(iid, None)
                else:
                    m[iid] = ft
                cur["itemFit"] = m
                save_settings(cur)
            player_local_cmd("refresh")
            return self.reply(200, "Framing: " + ft)
        if cmd == "titles":
            # titles, museum placard, clock overlay, font, and framing around pictures: kept on the frame
            with SETTINGS_LOCK:
                cur = load_settings()
                if q.get("font"):                      # the title font: sans (Inter), eo (Jost) or serif (Fraunces)
                    if q["font"] not in ("sans", "eo", "serif"):
                        return self.reply(400, "font: sans, eo or serif")
                    cur["font"] = q["font"]
                elif q.get("edges"):                   # around pictures: blur, mat, paper, black, or fill (smart crop)
                    if q["edges"] not in ("blur", "mat", "paper", "black", "fill"):
                        return self.reply(400, "edges: blur, mat, paper, black or fill")
                    cur["edges"] = q["edges"]
                elif q.get("style"):                   # title overlay style: caption or placard
                    if q["style"] not in ("caption", "placard"):
                        return self.reply(400, "style: caption or placard")
                    cur["titleStyle"] = q["style"]
                elif q.get("clock"):                   # corner clock: off, top-right, or bottom-right
                    if q["clock"] not in ("off", "top-right", "bottom-right"):
                        return self.reply(400, "clock: off, top-right or bottom-right")
                    cur["clock"] = q["clock"]
                elif "clock24h" in q:
                    cur["clock24h"] = q["clock24h"].lower() in ("on", "1", "true", "yes", "24")
                elif "clockDate" in q:
                    cur["clockDate"] = q["clockDate"].lower() in ("on", "1", "true", "yes")
                else:
                    cur["titles"] = q.get("value", "on").lower() in ("on", "1", "true", "yes")
                save_settings(cur)
            player_local_cmd("refresh")           # redraw the picture on screen immediately
            return self.reply(200, "Display updated")
        if cmd == "nightShift":                  # evening warm color shift (off, schedule, or auto on dim lux)
            with SETTINGS_LOCK:
                cur = load_settings()
                ns = dict(cur.get("nightShift") or {"mode": "off", "strength": "warm", "start": "20:00", "end": "07:00", "lux": 25})
                if "mode" in q:
                    m = q["mode"].strip().lower()
                    if m not in ("off", "schedule", "auto"):
                        return self.reply(400, "mode: off, schedule or auto")
                    ns["mode"] = m
                if "strength" in q:
                    s = q["strength"].strip().lower()
                    if s not in ("gentle", "warm", "candle"):
                        return self.reply(400, "strength: gentle, warm or candle")
                    ns["strength"] = s
                for key in ("start", "end"):
                    if key in q and q[key]:
                        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", q[key]):
                            return self.reply(400, key + ": HH:MM")
                        ns[key] = q[key]
                if q.get("lux") not in (None, ""):
                    try:
                        ns["lux"] = max(2, min(200, int(round(float(q["lux"])))))
                    except ValueError:
                        return self.reply(400, "lux must be a number")
                cur["nightShift"] = ns
                save_settings(cur)
            player_local_cmd("refresh")
            lbl = {"off": "Night Shift off", "schedule": "Night Shift scheduled (%s–%s)" % (ns["start"], ns["end"]),
                   "auto": "Night Shift auto (≤ %d lx)" % ns["lux"]}[ns["mode"]]
            return self.reply(200, lbl, {"nightShift": ns})
        if cmd == "weatherSearch":               # look up city lat/lon for optional corner-clock weather
            try:
                results = weather_search(q.get("q", ""))
                return self.reply(200, "ok", {"results": results})
            except Exception as ex:  # noqa: BLE001
                return self.reply(502, "Could not search locations: %s" % ex)
        if cmd == "weather":                     # configure optional Open-Meteo local weather on corner clock
            with SETTINGS_LOCK:
                cur = load_settings()
                wx = dict(cur.get("weather") or {"enabled": False, "unit": "f", "place": ""})
                if "enabled" in q:
                    wx["enabled"] = q["enabled"].lower() in ("on", "1", "true", "yes")
                if "unit" in q:
                    u = q["unit"].strip().lower()
                    if u not in ("f", "c"):
                        return self.reply(400, "unit: f or c")
                    wx["unit"] = u
                if "place" in q:
                    wx["place"] = _clean_text(q["place"], 80)
                if q.get("lat") not in (None, "") and q.get("lon") not in (None, ""):
                    try:
                        lat, lon = float(q["lat"]), float(q["lon"])
                        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                            raise ValueError
                        wx["lat"], wx["lon"] = round(lat, 4), round(lon, 4)
                    except ValueError:
                        return self.reply(400, "invalid lat/lon")
                cur["weather"] = wx
                save_settings(cur)
            fetched = None
            if wx.get("enabled") and wx.get("lat") is not None and wx.get("lon") is not None:
                try:
                    fetched = fetch_weather(wx["lat"], wx["lon"], wx.get("unit", "f"))
                except Exception:  # noqa: BLE001 - background thread retries later
                    WEATHER_NOW.set()
            else:
                WEATHER_NOW.set()
            player_local_cmd("refresh")
            msg = ("Weather: " + fetched["text"]) if fetched else ("Weather on" if wx.get("enabled") else "Weather off")
            return self.reply(200, msg, {"weather": dict(wx, current=fetched or read_weather_cache())})
        if cmd in ("hide", "unhide"):
            # hide an item of the frame's own slideshow (GitHub gallery, server copy, uploads) without deleting it
            # anywhere: kept on the frame, works offline. id = the player's item id ("local-..."), or the
            # current one when none is given.
            iid = q.get("id") or str((player_status() or {}).get("id", ""))
            if not iid.startswith("local-"):
                return self.reply(400, "only items of the frame's own slideshow can be hidden here")
            with HIDDEN_LOCK:
                items = [e for e in hidden_list() if e["id"] != iid]
                if cmd == "hide":
                    title = q.get("title") or item_titles().get(iid) or (player_status() or {}).get("title") or ""
                    items.append({"id": iid, "title": title, "at": int(time.time())})
                hidden_save(items)
            if cmd == "hide" and str((player_status() or {}).get("id")) == iid:
                player_local_cmd("next")          # away from it at once
            return self.reply(200, "Hidden" if cmd == "hide" else "Shown again")
        if cmd == "shuffle":
            # the slideshow's order: shuffled (on) or the gallery's own order (off)
            on = q.get("value", "on").lower() in ("on", "1", "true", "yes")
            settings_set(shuffle=on)
            return self.reply(200, "Shuffle " + ("on" if on else "off"))
        if cmd == "show":
            # show one picture now (from the picture browser); its album plays when it was not playing
            iid = q.get("id", "")
            found = [i for i in album_items() if i[0] == iid]
            if not found:
                return self.reply(404, "no such picture")
            with SETTINGS_LOCK:
                cur = load_settings()
                on = cur.get("albums") or []
                if on and found[0][2] not in on:
                    cur["albums"] = on + [found[0][2]]
                    save_settings(cur)
            with HIDDEN_LOCK:
                hid = hidden_list()
                if any(e["id"] == iid for e in hid):  # written only when it was hidden: nothing else needs storage
                    hidden_save([e for e in hid if e["id"] != iid])
            raw = iid[len("local-"):]
            player_local_cmd("show:" + raw)
            return self.reply(200, "Showing " + (found[0][1] or "the picture"))
        if cmd == "albumSheet":
            # the small pictures of one album in one JPEG (the live remote's picture browser)
            if q.get("album") is None:
                return self.reply(400, "album: an album name")
            land = q.get("landscape") in ("1", "true", "yes", "on")
            meta_only = q.get("meta") in ("1", "true", "yes", "on")
            return self.reply(200, "Sheet", album_sheet(q["album"], landscape=land, include_img=not meta_only))
        if cmd == "albumSheetImg":
            # raw JPEG for a generated contact sheet (avoids base64 bloat on control.html)
            key = q.get("key", "")
            if not re.fullmatch(r"[0-9a-f]{16}", key):
                return self.reply(400, "invalid key")
            path = os.path.join(SHEET_DIR, "eo1-sheet-%s.jpg" % key)
            if not os.path.isfile(path):
                return self.reply(404, "sheet not found")
            etag = "sheet-" + key
            cache = "private, max-age=86400, immutable"
            if self._not_modified(etag, cache, "image/jpeg"):
                return
            with open(path, "rb") as f:
                body = f.read()
            return self.reply(200, "", ctype="image/jpeg", body=body, cache=cache, etag=etag)
        if cmd == "albums":
            # which albums the frame plays: value = a JSON list of album keys ("Your pictures" = the phone's), or "all"
            v = q.get("value", "all")
            try:
                chosen = [] if v == "all" else json.loads(v)
                if not isinstance(chosen, list) or not all(isinstance(x, str) for x in chosen):
                    raise ValueError
            except ValueError:
                return self.reply(400, 'value: "all" or a JSON list of album names')
            settings_set(albums=chosen)
            player_local_cmd("next")              # on to a picture of the chosen albums at once
            return self.reply(200, "Playing " + (", ".join(chosen) if chosen else "all albums"), albums_info())
        if cmd == "deleteUpload":
            with UPLOADS_LOCK:
                items = uploads_index()
                keep = [e for e in items if e["id"] != q.get("id")]
                if len(keep) == len(items):
                    return self.reply(404, "no such picture")
                for ext in (".jpg", ".mp4"):
                    try:
                        os.remove(os.path.join(UPLOADS, q.get("id") + ext))
                    except OSError:
                        pass
                uploads_save(keep)
            return self.reply(200, "Deleted")
        if cmd == "setTime":
            # the phone's clock, when the frame has no network time (no RTC driver, internet down after a
            # power cut): the night cap and schedules need the time
            try:
                t = int(q.get("value", "0")) / 1000.0
            except ValueError:
                return self.reply(400, "value: milliseconds since 1970")
            if not 1704067200 <= t <= 4102444800:  # 2024-01-01 .. 2100-01-01
                return self.reply(400, "value: timestamp out of range")
            ntp = ntp_synced(fresh=True)
            tz = q.get("tz", "")
            # the phone's time zone, when eo1.txt does not set one: kept in state/timezone for the next boots
            if tz and not conf().get("timezone") and re.fullmatch(r"[A-Za-z_]+(/[A-Za-z0-9_+-]+){0,2}", tz) \
                    and os.path.exists("/usr/share/zoneinfo/" + tz) and os.path.realpath("/etc/localtime") != \
                    os.path.realpath("/usr/share/zoneinfo/" + tz):
                sh(["timedatectl", "set-timezone", tz])
                with open("/run/eo1-timezone", "w") as f:
                    f.write(tz)
                sh(["eo1-stick-write", "--put", "/run/eo1-timezone", STICK + "/state/timezone"])
            if not ntp and abs(t - time.time()) > 60:
                sh(["date", "-s", "@%d" % int(t)])
                return self.reply(200, "Clock set from the phone")
            return self.reply(200, "Clock already right" if ntp else "Clock within a minute")
        if cmd == "screenOffMode":
            mode = "dim" if q.get("value", "sleep").lower() == "dim" else "sleep"
            with open(OFF_MODE, "w") as f:
                f.write(mode)
            if not screen_is_on():                # off right now: switch to the new kind of off
                screen(False)
            return self.reply(200, "Screen off mode: " + mode)
        if cmd == "autoBrightness":
            ranged = any(k in q for k in ("min", "max", "offset"))
            if "value" in q or not ranged:        # only the range sent: on/off stays as it is
                AUTO["on"] = q.get("value", "on").lower() in ("on", "1", "true", "yes")
            curve_changed = False
            if q.get("curve") in ("low", "default", "high"):
                AUTO["curve"] = q["curve"]
                curve_changed = True
            rng = {}
            for k, lo, hi in (("min", 0, 100), ("max", 1, 100), ("offset", -50, 50)):
                if q.get(k) not in (None, ""):
                    try:
                        rng[k] = min(max(int(float(q[k])), lo), hi)
                    except ValueError:
                        return self.reply(400, k + " must be a number")
            if rng:                               # the range is kept across reboots
                AUTO.update(rng)
                settings_set(auto={k: AUTO[k] for k in ("min", "max", "offset")})
                if curve_changed:
                    auto_save()
                if "value" not in q:
                    return self.reply(200, "Automatic brightness range %d-%d %%, adjust %+d %%" % (
                        AUTO["min"], AUTO["max"], AUTO["offset"]))
            auto_save()
            if not AUTO["on"]:
                set_brightness(STATE["brightness"] or 255)
            return self.reply(200, "Automatic brightness %s (%s curve, %s lux now)" % (
                "on" if AUTO["on"] else "off", AUTO["curve"], AUTO["lux"]))
        if cmd == "stickHere":                   # the owner keeps a stick that came from another EO1: it belongs here now
            if not os.path.exists("/run/eo1-frame-id"):
                return self.reply(409, "This EO1 has no serial number to remember")
            rc, _, err = sh(["eo1-stick-write", "--put", "/run/eo1-frame-id", STICK + "/state/frame-id"], timeout=60)
            if rc != 0:
                return self.reply(500, "Could not write to the USB stick: %s" % (err or "").strip()[-120:])
            try:
                os.remove("/run/eo1-other-frame")
            except OSError:
                pass
            return self.reply(200, "OK, this stick now belongs to this EO1")
        if cmd == "setName":                     # to tell several EO1s apart, without taking the stick out
            name = clean_name(q.get("name", ""))
            if not name:
                return self.reply(400, "Use letters and digits, for example hall")
            if name == socket.gethostname():
                return self.reply(200, "It is already called %s" % name)
            err = set_name(name)
            if err:
                return self.reply(500, err)
            return self.reply(200, "Now called %s" % name, {"name": name})
        if cmd == "installEmmc":
            # value=check: can EO1bian be installed here (running from the stick)?
            # value=hide|show: hide or restore the install card on the control page
            # value=start&confirm=yes: install
            val = q.get("value", "check")
            if val in ("hide", "show"):
                with SETTINGS_LOCK:
                    cur = load_settings()
                    if val == "hide":
                        cur["hideInstall"] = True
                    else:
                        cur.pop("hideInstall", None)
                    save_settings(cur)
                return self.reply(200, "Install card hidden" if val == "hide" else "Install card shown")
            from_stick = "eo1root=" not in open("/proc/cmdline").read()
            emmc = emmc_installable()
            android = os.path.exists("/dev/disk/by-label/DATA")
            if val == "check":
                return self.reply(200, "Install", {"possible": from_stick and emmc, "fromStick": from_stick,
                                                   "android": android})
            if not (from_stick and emmc):
                return self.reply(409, "Install works only while the EO1 runs from the USB stick")
            if q.get("confirm") != "yes":
                return self.reply(400, "confirm=yes needed")
            with INSTALL_LOCK:
                inst = read_install()
                if inst and not inst.get("done") and not inst.get("error"):
                    return self.reply(409, "Already installing")
                with open("/run/eo1-install.json.tmp", "w") as f:
                    json.dump({"step": 0, "total": 5, "text": "Starting install"}, f)
                os.replace("/run/eo1-install.json.tmp", "/run/eo1-install.json")
                subprocess.Popen(["eo1-install-run"], start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return self.reply(200, "Installing: watch the EO1's screen (about 10 minutes)")
        if cmd == "update":
            # value=check: is there a newer release? value=apply: install it (trial boot, automatic rollback)
            v = q.get("value", "check")
            if v not in ("check", "apply"):
                return self.reply(400, "value: check or apply")
            if v == "apply" and not UPDATE_LOCK.acquire(blocking=False):
                return self.reply(409, "An update is already running")
            try:
                r = subprocess.run(["eo1-update", v], capture_output=True, text=True, timeout=600)
            finally:
                if v == "apply":
                    UPDATE_LOCK.release()
            try:
                d = json.loads(r.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                d = {"error": (r.stderr or "no answer").strip()[-200:]}
            if d.get("error"):
                return self.reply(502, "Update: " + d["error"], d)
            if v == "check":
                if d["available"]:
                    msg = "Version %s is available" % d["latest"]
                elif not d.get("latest") and d.get("notes"):
                    msg = "%s (%s)" % (d["notes"], d["current"])
                else:
                    msg = "Up to date (%s)" % d["current"]
                return self.reply(200, msg, d)
            return self.reply(200 if d.get("ok") else 409, d.get("message", ""), d)
        if cmd == "pairStart":
            # connect a computer: a one-time code (10 minutes) and the commands that use it
            code, expires = pairing.start()
            ip = wifi_status(fresh=True).get("ip") or ""
            host, local, _ = pairing.addresses(ip)
            return self.reply(200, "Code " + code, {"code": code, "expires": expires, "pcUrl": "http://" + local,
                                                     "pcUrlIp": "http://%s:2324/pc" % ip,
                                                     "commands": pairing.commands(code, ip), "host": host})
        if cmd == "liveRemote":
            # the live remote through ntfy: value=pair (a new key: an older phone link stops working), link, off.
            # pair with server=https://... (and ntfytoken=tk_... for a server with access tokens) moves to that server;
            # pair without a server keeps the current one and its token.
            v = q.get("value", "link")
            if v == "pair":
                server = q.get("server", "").strip().rstrip("/") or None
                token = q.get("ntfytoken", "").strip() or None
                if token and self.command != "POST":
                    return self.reply(405, "use POST (the token must not be in a URL)")
                if server and not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?(/[A-Za-z0-9._/-]*)?", server):
                    return self.reply(400, "server: an https:// address")
                if token and (not server or not ntfyremote.TOKEN_RE.match(token)):
                    return self.reply(400, "ntfytoken: an ntfy access token (tk_...), with its server")
                ntfyremote.pair(server, token)
            elif v == "off":
                ntfyremote.unpair()
                return self.reply(200, "Live remote off", {"liveRemote": ntfyremote.info()})
            elif v != "link":
                return self.reply(400, "value: pair, link or off")
            info = ntfyremote.info()
            if not info.get("paired"):
                return self.reply(404, "Not paired", {"liveRemote": info})
            if q.get("qr"):
                etag = hashlib.sha1(b"qr:" + info["link"].encode()).hexdigest()[:16]
                cache = "private, max-age=86400"
                if self._not_modified(etag, cache, "image/png"):
                    return
                return self.reply(200, "", ctype="image/png", body=qr_png(info["link"]), cache=cache, etag=etag)
            return self.reply(200, "Live remote ready", {"liveRemote": info})
        if cmd == "remoteAccess":
            # live control from anywhere through Tailscale: value=on (sign-in link), off, forget (sign out)
            v = q.get("value", "on")
            if v not in ("on", "off", "forget"):
                return self.reply(400, "value: on, off or forget")
            st = ts_set(v)
            return self.reply(200, {"on": "Remote access starting", "off": "Remote access off",
                                    "forget": "Remote access off and signed out"}[v], {"remote": st})
        if cmd == "sshKeys":
            return self.reply(200, "Keys", {"keys": pairing.listing(), "sshOn": subprocess.run(
                ["systemctl", "is-active", "ssh.service"], capture_output=True, text=True).stdout.strip() == "active"})
        if cmd == "sshRemove":
            try:
                ok = pairing.remove(int(q.get("index", "-1")))
            except ValueError:
                ok = False
            return self.reply(200 if ok else 400, "Computer removed" if ok else "No such computer")
        if cmd == "showAddress":
            # the control page's address and QR code on the screen for a minute (a 4 s press on the button)
            w = wifi_status(fresh=True)
            if not w.get("ip"):
                return self.reply(400, "No network")
            with open("/run/eo1-setup-done.json.tmp", "w") as f:
                json.dump({"ssid": w.get("ssid") or "", "ip": w["ip"], "url": "http://%s:2324/" % w["ip"],
                           "at": time.time(), "title": "Control this EO1"}, f)
            os.replace("/run/eo1-setup-done.json.tmp", "/run/eo1-setup-done.json")
            player_local_cmd("")
            return self.reply(200, "Address shown on the screen")
        if cmd == "setupAp":
            # the EO1's own setup Wi-Fi: value=start (the EO1 leaves your network!) or stop
            v = q.get("value", "start")
            if v not in ("start", "stop"):
                return self.reply(400, "value: start or stop")
            subprocess.Popen(["eo1-setup-ap", v], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return self.reply(200, "Setup Wi-Fi " + ("starting: join it from your phone" if v == "start" else "stopping"))
        if cmd == "setupScan":
            try:
                nets = json.load(open("/run/eo1-ap/scan.json"))
            except (OSError, ValueError):
                nets = []
            return self.reply(200, "Scan", {"networks": nets})
        if cmd == "setupWifi":
            if self.command != "POST":
                return self.reply(405, "use POST (the password must not be in a URL)")
            ssid, psk = q.get("ssid", ""), q.get("psk", "")
            if not os.path.exists("/run/eo1-setup-ap.json"):
                return self.reply(400, "The setup Wi-Fi is not running")
            ok, msg = eo1wifi.add(ssid, psk, connect=False)
            if not ok:
                return self.reply(400, msg)
            subprocess.Popen(["eo1-setup-ap", "try", ssid], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return self.reply(200, "Connecting to " + ssid)
        if cmd == "schedule":
            # screen off in up to two windows a day, e.g. off=23:00 on=07:00 (and off2/on2); enabled=on|off
            wins = None
            if "off" in q or "off2" in q:
                wins = []
                for a, b in (("off", "on"), ("off2", "on2")):
                    if q.get(a) and q.get(b):
                        for t in (q[a], q[b]):
                            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
                                return self.reply(400, "times are HH:MM")
                        wins.append({"off": q[a], "on": q[b]})
            with SETTINGS_LOCK:
                cur = load_settings()
                sch = cur.get("schedule", {"enabled": False, "windows": []})
                if "enabled" in q:
                    sch["enabled"] = q["enabled"].lower() in ("on", "1", "true", "yes")
                if wins is not None:
                    sch["windows"] = wins
                cur["schedule"] = sch
                save_settings(cur)
            SCHEDULE_WAKE.set()
            w = ", ".join("off %s-%s" % (x["off"], x["on"]) for x in sch["windows"]) or "no times"
            return self.reply(200, "Schedule %s (%s)" % ("on" if sch.get("enabled") else "off", w))
        if cmd == "interval":
            # how long each picture stays in the EO1's own slideshow, in seconds (0 = the gallery's own times,
            # "keep" = the picture stays until next/previous)
            if q.get("value") == "keep":
                v = -1
            else:
                try:
                    v = max(0, min(int(q.get("value", "0")), 7 * 86400))
                except ValueError:
                    return self.reply(400, "value: seconds or keep")
                if 0 < v < 10:
                    v = 10
            settings_set(interval=v)
            player_local_cmd("refresh")
            if v < 0:
                return self.reply(200, "Keeps this picture")
            return self.reply(200, "Each picture: %s" % ("as set in the gallery" if not v else
                                                         "%d s" % v if v < 60 else
                                                         "%d min" % (v // 60) if v % 3600 else "%d h" % (v // 3600)))
        if cmd == "setUrl":
            return self.reply(200, "The native player has no start URL (ignored)")
        if cmd == "poll":
            pid = native_player()
            if pid:
                os.kill(pid, signal.SIGUSR1)
                return self.reply(200, "Poll")
            try:
                js("window.eo1Poll&&eo1Poll()")
            except Exception as e:  # noqa - Chromium busy or restarting: the page polls by itself anyway
                return self.reply(503, f"Browser busy, page will poll by itself ({e.__class__.__name__})")
            return self.reply(200, "Poll")
        if cmd in ("reload", "loadStartURL") and native_player():
            sh("systemctl restart eo1-player")
            return self.reply(200, "Restarting player")
        if cmd in ("reload", "loadStartURL"):
            devtools("Page.navigate", {"url": c["server"]})
            return self.reply(200, "Loading " + c["server"])
        if cmd in ("loadURL", "loadUrl"):
            url = q.get("url")
            if not url:
                return self.reply(400, "Missing url")
            devtools("Page.navigate", {"url": url})
            return self.reply(200, "Loading " + url)
        if cmd == "getSnapshot":                 # a full-size screenshot
            cmd = "getScreenshot"
        if cmd in ("getScreenshot", "screenshot") and native_player():
            # what the panel really shows, read back from the display controller (eo1-grab), video included
            try:
                return self.reply(200, "", ctype="image/jpeg" if cmd == "screenshot" else "image/png",
                                  body=panel_shot(int(q.get("w", "270" if cmd == "screenshot" else "1080")),
                                                  int(q.get("q", "60")), cmd == "screenshot", c))
            except Exception:  # noqa - fall back to the server's idea of the picture (not for the frame's own slideshow)
                if c.get("source") == "github":
                    return self.reply(503, "no screenshot right now")
            # fallback: the picture the player shows, from the server (videos: their poster)
            ps = player_status()
            base = c["server"].split("/frame")[0]
            with urllib.request.urlopen(f"{base}/api/frame/state?scr=1080x1920", timeout=8) as r:
                item = (json.load(r) or {}).get("item") or {}
            url = item.get("url") if item.get("type") in (None, "image") else item.get("poster")
            if not url:
                return self.reply(404, "nothing to show")
            with urllib.request.urlopen(base + url, timeout=15) as r:
                data = r.read()
            from PIL import Image
            im = Image.open(io.BytesIO(data)).convert("RGB")
            w = max(32, min(1920, int(q.get("w", "270"))))
            im = im.resize((w, max(1, round(im.height * w / im.width))))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=max(10, min(95, int(q.get("q", "60")))), optimize=True, progressive=True)
            return self.reply(200, "", ctype="image/jpeg", body=buf.getvalue())
        if cmd in ("getScreenshot", "screenshot"):
            png = screenshot_png()
            if cmd == "screenshot":
                from PIL import Image
                im = Image.open(io.BytesIO(png)).convert("RGB")
                w = max(32, min(1920, int(q.get("w", "270"))))
                im = im.resize((w, max(1, round(im.height * w / im.width))))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=max(10, min(95, int(q.get("q", "60")))), optimize=True, progressive=True)
                return self.reply(200, "", ctype="image/jpeg", body=buf.getvalue())
            return self.reply(200, "", ctype="image/png", body=png)
        if cmd == "wifiStatus":
            return self.reply(200, "Wi-Fi status", wifi_status(fresh=True))
        if cmd == "wifiScan":
            if not eo1wifi.nm_mode():
                return self.reply(200, "Scan", {"networks": eo1wifi.scan()})
            _, out, _ = nm("-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes", timeout=30)
            nets, seen = [], set()
            for line in out.splitlines():
                p = line.split(":")
                if len(p) >= 3 and p[0] and p[0] not in seen:
                    seen.add(p[0])
                    nets.append({"ssid": p[0], "signal": int(p[1]) if p[1].isdigit() else None,
                                 "security": "open" if not p[2] else "wpa"})
            return self.reply(200, "Scan", {"networks": nets})
        if cmd == "gallery":
            # GitHub gallery settings from the app: repo, branch, source; the read token goes to the boot
            # partition's state/ (never into a URL, never into eo1.txt). state/gallery.conf survives reboots.
            if self.command != "POST":
                return self.reply(405, "use POST (the token must not be in a URL)")
            cur = conf()
            repo = q.get("repo", cur.get("github_repo", "")).strip()
            branch = (q.get("branch") or cur.get("github_branch") or "eo1").strip()
            source = q.get("source", cur.get("source", "auto")).strip()
            if source not in ("auto", "server", "github"):
                return self.reply(400, "source: auto, server or github")
            if repo and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
                return self.reply(400, "repo: owner/name")
            if not valid_branch(branch):
                return self.reply(400, "branch: invalid branch name")
            token = q.get("github_token", "").strip()   # not "token": that is the agent's own access word
            if token:
                try:
                    put_secret(token, STICK + "/state/github-token")
                except RuntimeError as e:
                    return self.reply(500, "the token: %s" % e)
            # live: the same keys in eo1.conf, the player restarted when the source changed, a sync now
            save_gallery_conf(github_repo=repo, github_branch=branch, source=source)
            if source != cur.get("source", "auto"):
                sh("systemctl restart eo1-player")
            if repo:
                sh("systemctl start --no-block eo1-gallery-sync.service")
            return self.reply(200, "Gallery %s (%s), source %s%s" % (repo or "none", branch, source,
                                                                   ", token saved" if token else ""))
        if cmd in ("immich", "immichAlbums"):
            # Immich: the server, its API key (POST only: never in a URL) and the albums to show.
            # immichAlbums lists the server's albums (with a new key, or the saved one); immich saves the choice;
            # immich with off=1 stops using Immich (the GitHub gallery, if set up, plays again)
            if self.command != "POST":
                return self.reply(405, "use POST (the API key must not be in a URL)")
            if cmd == "immich" and q.get("off") == "1":
                save_gallery_conf(immich_url="", immich_albums="")
                sh("systemctl start --no-block eo1-gallery-sync.service")
                return self.reply(200, "Immich is off")
            url = (q.get("url") or c.get("immich_url", "")).strip().rstrip("/")
            if not IMMICH_URL.fullmatch(url):
                return self.reply(400, "The Immich address, e.g. http://192.168.1.20:2283")
            key = q.get("immich_key", "").strip()
            if not key and os.path.exists(IMMICH_KEY):
                key = open(IMMICH_KEY).read().strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", key):
                return self.reply(400, "The API key from Immich (Account settings > API keys)")
            try:
                albums = immich_albums(url, key, fresh=(cmd == "immichAlbums"))
            except urllib.error.HTTPError as e:
                return self.reply(400, "Immich said %d: %s" % (e.code, "wrong API key, or it may not read albums"
                                                               if e.code in (401, 403) else e.reason))
            except Exception as e:  # noqa: BLE001
                return self.reply(400, "No answer from %s (%s)" % (url, str(e)[:80]))
            if cmd == "immichAlbums":
                return self.reply(200, "%d albums" % len(albums), {"albums": albums})
            chosen = [a for a in q.get("albums", "").split(",") if a.strip()]
            if not chosen or not all(IMMICH_ID.fullmatch(a) for a in chosen):
                return self.reply(400, "Pick at least one album")
            known = {a["id"]: a["name"] for a in albums}
            if any(a not in known for a in chosen):
                return self.reply(400, "That album is not on the server (any more)")
            if q.get("immich_key", "").strip():
                try:
                    put_secret(key, IMMICH_KEY)
                except RuntimeError as e:
                    return self.reply(500, "the API key: %s" % e)
            save_gallery_conf(immich_url=url, immich_albums=",".join(chosen))
            with SETTINGS_LOCK:                  # only some albums play: the Immich ones just picked play too
                cur = load_settings()
                on = cur.get("albums") or []
                if on and any(known[a] not in on for a in chosen):
                    cur["albums"] = on + [known[a] for a in chosen if known[a] not in on]
                    save_settings(cur)
            sh("systemctl start --no-block eo1-gallery-sync.service")
            return self.reply(200, "Immich: %s - the pictures arrive within a few minutes"
                              % ", ".join(known[a] for a in chosen))
        if cmd == "wifiAdd":
            if self.command != "POST":
                return self.reply(405, "use POST (the password must not be in a URL)")
            ok, msg = add_wifi(q.get("ssid", ""), q.get("psk", ""), q.get("connect") == "1")
            return self.reply(200 if ok else 400, msg)
        if cmd == "restartApp":
            unit = "eo1-player" if os.path.exists("/run/eo1-player-native") else "eo1-kiosk"
            sh("systemctl restart " + unit)
            return self.reply(200, "Restarting " + unit)
        if cmd == "backup":                      # stream settings, hidden list, eo1.conf, and optionally all uploads
            include_photos = q.get("photos", "1").lower() not in ("0", "false", "no", "off")
            safe_host = re.sub(r"[^A-Za-z0-9_.-]+", "-", socket.gethostname()) or "eo1"
            stamp = time.strftime("%Y-%m-%d")
            kind = "full" if include_photos else "settings"
            fname = "%s-backup-%s-%s.tar.gz" % (safe_host, kind, stamp)
            self.send_response(200)
            self.send_header("Content-Type", "application/gzip")
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % fname)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            cw = _ChunkedWriter(self.wfile)
            build_backup_tar(cw, include_photos=include_photos)
            cw.finish()
            return
        if cmd == "log":
            _, out, _ = sh("journalctl -b --no-pager -n 300", timeout=20)
            return self.reply(200, "", ctype="text/plain; charset=utf-8", body=out.encode())
        return self.reply(400, "Unknown cmd: " + cmd)


def add_wifi(ssid, psk, connect=True):
    if not eo1wifi.nm_mode():
        return eo1wifi.add(ssid, psk, connect)
    if not ssid or len(ssid) > 32:
        return False, "ssid must be 1-32 characters"
    if psk and not 8 <= len(psk) <= 63:
        return False, "WPA password must be 8-63 characters"
    nm("con", "delete", "id", ssid)
    args = ["con", "add", "type", "wifi", "ifname", "*", "con-name", ssid, "ssid", ssid,
            "connection.autoconnect", "yes", "connection.autoconnect-priority", "1" if ssid.lower() == "eo1" else "10"]
    if psk:
        args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", psk]
    rc, out, err = nm(*args)
    if rc != 0:
        return False, (err or out).strip()[:200]
    if connect:
        nm("con", "up", "id", ssid, timeout=45)
    return True, f"Network {ssid} saved"


# ------------------------------------------------------------------ boot splash
FB_W, FB_H = 1920, 1080          # the panel as U-Boot/the framebuffer see it (landscape)
# s between splash writes to the boot partition. Each write is ~3.3 MB (splash.fb.gz + last.jpg), the only
# regular write to the eMMC: every 5 min with a changing slideshow was up to ~950 MB a day. Every 30 min plus
# right when the screen goes off (SPLASH_NOW) is ~160 MB a day at most, and the boot picture is still recent.
SPLASH_MIN_INTERVAL = 1800


def splash_images(jpeg_bytes, rotate, want=("bmp", "fb", "jpeg", "rgba")):
    """The picture as the frame shows it (fit: contain on black) in the requested forms:
    bmp  - 8-bit BMP on the raw landscape framebuffer (kept for make-splash.py compatibility);
    fb   - the same as raw little-endian RGB565 (what imx-drm's fb0 uses), gzipped, for the initramfs;
    jpeg - upright, as the desktop shows it, for boot.html / player last picture;
    rgba - upright, 32-bit BGRA gzipped for cage in legacy browser mode."""
    import gzip
    from PIL import Image, ImageOps
    im = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    r = int(rotate or 0) % 360
    desk = (FB_H, FB_W) if r in (90, 270) else (FB_W, FB_H)
    canvas = ImageOps.pad(im, desk, color=(0, 0, 0))
    fb = canvas.rotate((360 - r) % 360, expand=True) if r else canvas
    out = {}
    if "bmp" in want:
        bmp = io.BytesIO()
        fb.convert("P", palette=Image.ADAPTIVE, colors=256).save(bmp, "BMP")
        out["bmp"] = bmp.getvalue()
    if "fb" in want:
        try:
            fb565 = fb.convert("BGR;16").tobytes()
        except ValueError:
            raw_rgb = fb.tobytes()
            buf565 = bytearray((len(raw_rgb) // 3) * 2)
            j = 0
            for i in range(0, len(raw_rgb), 3):
                v = ((raw_rgb[i] & 0xF8) << 8) | ((raw_rgb[i + 1] & 0xFC) << 3) | (raw_rgb[i + 2] >> 3)
                buf565[j] = v & 0xFF
                buf565[j + 1] = v >> 8
                j += 2
            fb565 = bytes(buf565)
        out["fb"] = gzip.compress(fb565, compresslevel=6)
    if "jpeg" in want:
        jpeg = io.BytesIO()
        canvas.save(jpeg, "JPEG", quality=88)
        out["jpeg"] = jpeg.getvalue()
    if "rgba" in want:
        out["rgba"] = gzip.compress(canvas.convert("RGBA").tobytes("raw", "BGRA"), compresslevel=6)
    return out


def _splash_source(c):
    """Return (key, bytes) for the currently shown picture (LAN server or standalone local player), or (None, None)."""
    srv = (c.get("server") or "").strip()
    if srv:
        base = srv.split("/frame")[0]
        with urllib.request.urlopen(f"{base}/api/frame/state?scr={FB_H}x{FB_W}", timeout=5) as r:
            st = json.load(r)
        item = st.get("item") or {}
        url = item.get("url") if item.get("type") in (None, "image") else item.get("poster")
        if not url or st.get("blank"):
            return None, None
        return url, lambda: urllib.request.urlopen(base + url, timeout=20).read()
    ps = player_status() or {}
    url = str(ps.get("url") or "")
    if not url.startswith("file://") or ps.get("showing") in ("blank", "setup", "welcome"):
        return None, None
    path = url[7:]
    if path.endswith(".n2.eo1.mp4"):
        path = path.replace("/vid/", "/img/")[:-len(".n2.eo1.mp4")] + ".poster.jpg"
    if not os.path.isfile(path):
        return None, None
    return path, lambda: open(path, "rb").read()


def _splash_should_fetch(last_write, now_wanted, now=None):
    """Gate before _splash_source(): skip server/disk probes when screen is off or interval has not elapsed."""
    if now_wanted:
        return True
    if not screen_is_on():
        return False
    if last_write and (time.monotonic() if now is None else now) - last_write < SPLASH_MIN_INTERVAL:
        return False
    return True


def splash_thread():
    """Keep state/splash.fb.gz and state/last.jpg on the boot partition = the picture currently on the frame,
    so the next boot shows it ~2 s after power-on."""
    last_url, last_write = None, 0.0
    time.sleep(120)       # the image work must not compete with the boot
    while True:
        now_wanted = SPLASH_NOW.wait(20)
        SPLASH_NOW.clear()
        if now_wanted:
            time.sleep(120)
            now_wanted = not screen_is_on()
        try:
            c = conf()
            if not os.path.isdir(STICK + "/state"):
                continue
            if not _splash_should_fetch(last_write, now_wanted):
                continue
            url, loader = _splash_source(c)
            if not url:
                continue
            rot = effective_rotate(c)
            splash_key = (url, rot)
            if splash_key == last_url:
                continue
            data = loader()
            # no splash.bmp any more: the EO1 U-Boot never shows it (2 MB on a 20 MB boot partition)
            names = {"fb": "splash.fb.gz", "jpeg": "last.jpg", "rgba": "splash.rgba.gz"}
            stale = ""
            if native_player():
                # the cage background is only for player=browser; 4 MB the 20 MB boot partition cannot spare
                del names["rgba"]
                stale = f"rm -f {STICK}/state/splash.rgba.gz; "
            imgs = splash_images(data, rot, want=tuple(names))
            try:
                for k, n in names.items():
                    with open("/run/" + n, "wb") as f:
                        f.write(imgs[k])
                script = stale + " && ".join(f"cp -f /run/{n} {STICK}/state/{n}.tmp && mv -f {STICK}/state/{n}.tmp {STICK}/state/{n}"
                                     for n in names.values())
                rc, _, err = sh(["eo1-stick-write", "sh", "-c", script], timeout=120)
                if rc == 0:
                    last_url, last_write = splash_key, time.monotonic()
                else:  # e.g. the partition was full: never leave half-written .tmp files behind
                    sh(["eo1-stick-write", "sh", "-c", f"rm -f {STICK}/state/*.tmp"], timeout=60)
            finally:
                for n in names.values():
                    try:
                        os.unlink("/run/" + n)
                    except OSError:
                        pass
        except Exception:  # noqa - the splash is cosmetic; never let it kill the agent
            pass


def keys_thread():
    """EO1 capacitive keys (MPR121) and any other key: short press toggles the screen like the Android app.
    Only active when an evdev keyboard-type device exists; harmless otherwise."""
    try:
        import evdev
    except ImportError:
        return
    seen = set()
    while True:
        try:
            for path in evdev.list_devices():
                if path in seen:
                    continue
                dev = evdev.InputDevice(path)
                name = (dev.name or "").lower()
                if "mpr121" in name or "touchkey" in name or "gpio-keys" in name:
                    seen.add(path)
                    threading.Thread(target=key_loop, args=(dev,), daemon=True).start()
                else:
                    dev.close()
        except Exception:  # noqa
            pass
        time.sleep(10)


def key_loop(dev):
    import evdev
    down = {}
    for ev in dev.read_loop():
        if ev.type != evdev.ecodes.EV_KEY:
            continue
        if ev.value == 1:
            down[ev.code] = time.monotonic()
        elif ev.value == 0 and ev.code in down:
            held = time.monotonic() - down.pop(ev.code)
            if held < 0.8:
                manual_screen(not screen_is_on())
            elif native_player():
                player_local_cmd("next")
            else:
                try:
                    js("window.eo1Poll&&eo1Poll()")
                except Exception:  # noqa
                    pass


def server_asleep(c):
    """True when the server's schedule says the frame should be dark right now (quiet hours)."""
    try:
        base = c["server"].split("/frame")[0]
        with urllib.request.urlopen(f"{base}/api/schedule", timeout=4) as r:
            return bool(json.load(r).get("asleep"))
    except Exception:  # noqa
        return False


def ensure_screen_at_start():
    """A boot or an agent restart must not leave the panel dark: on, unless the server says it is sleep time.
    Retries for a while because the server may not be reachable yet (Wi-Fi comes up after the agent)."""
    if os.path.exists(MANUAL_OFF):
        return                                   # switched off by hand: an agent restart must not light it
    c = conf()
    if not (c.get("server") or "").strip():
        screen(True)
        return
    for _ in range(30):
        c = conf()
        if not (c.get("server") or "").strip():
            screen(True)
            return
        if server_reachable(c["server"], fresh=True):
            screen(not server_asleep(c))     # quiet hours: dark again (the initramfs lit the panel with the splash)
            return
        time.sleep(2)
    screen(True)


def clock_thread():
    """No RTC driver: after a power cut the clock is wrong until NTP syncs, and NTP needs DNS and the internet.
    The night brightness cap and the logs need the time, so take it from the server's HTTP Date header
    whenever NTP has not synced (checked after 60 s, then every 10 min until it has)."""
    if not (conf().get("server") or "").strip():
        return
    time.sleep(60)
    while True:
        try:
            srv = (conf().get("server") or "").strip()
            if not srv:
                return
            synced = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                    capture_output=True, text=True, timeout=5).stdout.strip() == "yes"
            if synced:
                return
            base = srv.split("/frame")[0]
            with urllib.request.urlopen(base + "/healthz", timeout=5) as r:
                hdr = r.headers.get("Date")
            if hdr:
                import email.utils
                t = email.utils.parsedate_to_datetime(hdr).timestamp()
                if abs(t - time.time()) > 60:
                    subprocess.run(["date", "-s", "@%d" % int(t)], capture_output=True, timeout=5)
                    print("clock set from the server: %s" % hdr, flush=True)
        except Exception:  # noqa - try again later
            pass
        time.sleep(600)


def main():
    try:
        STATE["brightness"] = int(open(WANTED).read().strip())
    except (OSError, ValueError):
        STATE["brightness"] = 255          # boot: full (the night cap still applies), not the initramfs' value
    threading.Thread(target=ensure_screen_at_start, daemon=True).start()
    threading.Thread(target=keys_thread, daemon=True).start()
    threading.Thread(target=splash_thread, daemon=True).start()
    threading.Thread(target=night_thread, daemon=True).start()
    threading.Thread(target=clock_thread, daemon=True).start()
    threading.Thread(target=auto_thread, daemon=True).start()
    threading.Thread(target=schedule_thread, daemon=True).start()
    threading.Thread(target=weather_thread, daemon=True).start()
    threading.Thread(target=welcome_upload_thread, daemon=True).start()
    # the live remote: started a little later, once this agent answers on its own port
    threading.Timer(5, ntfyremote.start, args=(local_api, lambda w: panel_shot(w, 70, True, conf()))).start()

    ThreadingHTTPServer.daemon_threads = True

    def port80():                             # the short forms: eo1.local/pc and eo1.local/<code> (no :2324)
        try:
            ThreadingHTTPServer(("0.0.0.0", 80), H).serve_forever()
        except OSError:
            pass
    threading.Thread(target=port80, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()


if __name__ == "__main__":
    main()
