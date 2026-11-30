"""Offline regression tests for EO1bian reliability and recovery fixes.
  python -I build/test_reliability.py
Tests OTA version ordering and backup/restore flow, buttons dim-mode & I2C handling, monotonic pairing TTL,
ntfyremote validation/reset, player-layers source=auto server reconnect & gallery ordering, standalone splash
resolution, and gallery-template/build.py RGBA+ICC alpha preservation and missing-poster rebuild."""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time

from PIL import Image, ImageCms

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "overlay", "usr", "local", "lib", "eo1")
BIN = os.path.join(ROOT, "overlay", "usr", "local", "bin")
sys.path.insert(0, LIB)

failed = False


def check(name, ok):
    global failed
    print(("ok   " if ok else "FAIL ") + name)
    failed |= not ok


def load_script(mod_name, path):
    loader = importlib.machinery.SourceFileLoader(mod_name, path)
    spec = importlib.util.spec_from_loader(mod_name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


# 1. eo1-update vtuple prerelease ordering
upd = load_script("eo1_update", os.path.join(BIN, "eo1-update"))
check("vtuple: rc1 < rc2", upd.vtuple("v1.0.0-rc1") < upd.vtuple("v1.0.0-rc2"))
check("vtuple: rc2 < rc10", upd.vtuple("v1.0.0-rc2") < upd.vtuple("v1.0.0-rc10"))
check("vtuple: rc10 < release", upd.vtuple("v1.0.0-rc10") < upd.vtuple("v1.0.0"))
check("vtuple: release < patch", upd.vtuple("v1.0.0") < upd.vtuple("v1.0.1"))
check("vtuple: 0 < rc1", upd.vtuple("0") < upd.vtuple("v1.0.0-rc1"))

# 2. eo1-boot-write do_write() backup -> pending -> overwrite -> restore flow
with tempfile.TemporaryDirectory() as tmp:
    bw_src = open(os.path.join(BIN, "eo1-boot-write"), encoding="utf-8").read()
    start = bw_src.index("do_write() {")
    end = bw_src.index("\n}\n", start) + 3
    do_write_fn = bw_src[start:end].replace("/media/eo1usb/trial/pending", os.path.join(tmp, "trial", "pending"))
    stick = os.path.join(tmp, "stick")
    os.makedirs(os.path.join(stick, "patches"))
    os.makedirs(os.path.join(tmp, "trial"))
    orig = os.path.join(stick, "patches", "10-eo1.tar.gz")
    newf = os.path.join(tmp, "new.tar.gz")
    open(orig, "wb").write(b"v1-good")
    open(newf, "wb").write(b"v2-broken")
    script = (
        f"set -e\n{do_write_fn}\n"
        f'do_write "{stick}" "patches/10-eo1.tar.gz" "__backup__"\n'
        f'printf "patches/10-eo1.tar.gz\\n" > "{tmp}/trial/pending"\n'
        f'do_write "{stick}" "patches/10-eo1.tar.gz" "{newf}"\n'
        f'do_write "{stick}" "patches/10-eo1.tar.gz" "{newf}"\n'
    )
    r = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
    check("boot-write: backup + armed write succeeds", r.returncode == 0)
    check("boot-write: .bak preserved v1-good", open(orig + ".bak", "rb").read() == b"v1-good")
    check("boot-write: target updated to v2-broken", open(orig, "rb").read() == b"v2-broken")
    r2 = subprocess.run(["sh", "-c", f'set -e\n{do_write_fn}\ndo_write "{stick}" "patches/10-eo1.tar.gz" ""\n'],
                        capture_output=True, text=True)
    check("boot-write: restore puts v1-good back", r2.returncode == 0 and open(orig, "rb").read() == b"v1-good")

# 3. eo1-stick-write exits non-zero when /media/eo1usb is not mounted
if not os.path.ismount("/media/eo1usb"):
    r = subprocess.run(["sh", os.path.join(BIN, "eo1-stick-write"), "true"], capture_output=True, text=True)
    check("eo1-stick-write: non-zero exit when unmounted", r.returncode != 0)

# 4. buttons.py dim-mode screen_is_on(), URL encoding, short I2C read
import buttons  # noqa: E402

orig_exists = buttons.os.path.exists
buttons.os.path.exists = lambda p: True if p == "/run/eo1-dimmed" else orig_exists(p)
check("buttons: screen_is_on() is False when /run/eo1-dimmed exists", buttons.screen_is_on() is False)
buttons.os.path.exists = orig_exists

seen_urls = []


class _FakeResp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b"{}"


orig_urlopen = buttons.urllib.request.urlopen
orig_conf = buttons.conf
buttons.conf = lambda: {"token": "a&b#c+d e"}
buttons.urllib.request.urlopen = lambda url, timeout=5: (seen_urls.append(url), _FakeResp())[1]
buttons.agent("screenOn")
buttons.urllib.request.urlopen = orig_urlopen
buttons.conf = orig_conf
check("buttons: agent() URL-encodes token", seen_urls and "token=a%26b%23c%2Bd+e" in seen_urls[0])

r_fd, w_fd = os.pipe()
os.write(w_fd, b"\x01")
os.close(w_fd)
chip = object.__new__(buttons.MPR121)
chip.fd = r_fd
orig_os_write = buttons.os.write
buttons.os.write = lambda fd, data: len(data)
try:
    chip.status()
    check("buttons: short I2C read raises OSError", False)
except OSError:
    check("buttons: short I2C read raises OSError", True)
finally:
    buttons.os.write = orig_os_write
    os.close(r_fd)

# 5. pairing.py monotonic TTL survives wall-clock jump
import pairing  # noqa: E402

code, _ = pairing.start()
orig_time = pairing.time.time
pairing.time.time = lambda: orig_time() + 86400 * 365
try:
    check("pairing: valid code survives wall-clock jump", pairing.check(code, use=True))
finally:
    pairing.time.time = orig_time

# 6. ntfyremote.py NaN/bool rejection and restart() state reset
import ntfyremote as nr  # noqa: E402

now_ms = int(time.time() * 1000)
check("ntfyremote: NaN timestamp refused", not nr.accept({"c": "next", "ts": float("nan"), "n": "nan-nonce-1"}))
check("ntfyremote: inf timestamp refused", not nr.accept({"c": "next", "ts": float("inf"), "n": "inf-nonce-1"}))
check("ntfyremote: bool timestamp refused", not nr.accept({"c": "next", "ts": True, "n": "bool-nonce-1"}))
check("ntfyremote: bool interval refused", nr.run_command(lambda *a, **k: "ok", {"c": "interval", "v": True}).startswith("interval:"))
check("ntfyremote: bool brightness refused", nr.run_command(lambda *a, **k: "ok", {"c": "brightness", "v": True}).startswith("brightness:"))
nr._state["sent"] = ["local-1"]
nr._state["last_sig"] = "sig"
nr._state["sheet"] = "album"
nr._api = None
nr.restart()
check("ntfyremote: restart resets sent/last_sig/sheet",
      nr._state["sent"] == [] and nr._state["last_sig"] is None and nr._state["sheet"] is None)

# 7. player-layers.py Gallery order preservation & source=auto server re-probe
pl = load_script("player_layers", os.path.join(LIB, "player-layers.py"))
with tempfile.TemporaryDirectory() as tmp:
    g1 = os.path.join(tmp, "g1")
    g2 = os.path.join(tmp, "g2")
    os.makedirs(g1)
    os.makedirs(g2)
    man1 = {"settings": {"shuffle": False}, "items": [
        {"id": "a", "type": "image", "file": "a.jpg", "duration": 60},
        {"id": "b", "type": "image", "file": "b.jpg", "duration": 60},
    ]}
    man2 = {"settings": {"shuffle": False}, "items": [
        {"id": "a", "type": "image", "file": "a.jpg", "duration": 60},
        {"id": "b", "type": "image", "file": "b.jpg", "duration": 60},
        {"id": "c", "type": "image", "file": "c.jpg", "duration": 60},
    ]}
    json.dump(man1, open(os.path.join(g1, "manifest.json"), "w"))
    json.dump(man2, open(os.path.join(g2, "manifest.json"), "w"))
    active_dir = [g1]
    pl.gallery_dir = lambda: active_dir[0]
    pl.UPLOADS = os.path.join(tmp, "uploads")
    pl.HIDDEN = os.path.join(tmp, "hidden.json")
    pl.SETTINGS = os.path.join(tmp, "settings.json")
    pl.PLAYER_CMD = os.path.join(tmp, "player.cmd")
    gal = pl.Gallery()
    gal.load()
    gal.pos = 1  # currently showing "b"
    active_dir[0] = g2
    gal.load()
    check("player-layers: dir change reloads & keeps non-shuffle order",
          gal.order == ["a", "b", "c"] and gal.pos == 1)

    p = object.__new__(pl.Player)
    p.base = "http://lan.example"
    probes = []
    server_up = [False]

    def fake_get(url, timeout=8):
        probes.append(url)
        if not server_up[0]:
            raise OSError("offline")
        return json.dumps({"item": {"id": "srv-1", "type": "image", "url": "/img/1.jpg"}}).encode()

    p.get = fake_get
    st, fails, lp = p._poll_state("auto", 3, gal, time.monotonic() - 10)
    check("player-layers: source=auto stays on local gallery before 60 s probe",
          st["item"]["id"].startswith("local-") and fails == 3 and len(probes) == 0)
    server_up[0] = True
    st, fails, lp = p._poll_state("auto", 3, gal, time.monotonic() - 61)
    check("player-layers: source=auto reconnects to server after 60 s probe",
          st["item"]["id"] == "srv-1" and fails == 0 and len(probes) == 1)

# 8. agent.py standalone _splash_source() & LightSensor short read
import agent  # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    img_dir = os.path.join(tmp, "img")
    vid_dir = os.path.join(tmp, "vid")
    os.makedirs(img_dir)
    os.makedirs(vid_dir)
    poster = os.path.join(img_dir, "clip1.poster.jpg")
    open(poster, "wb").write(b"poster-bytes")
    orig_ps = agent.player_status
    agent.player_status = lambda: {"showing": "video", "url": "file://" + os.path.join(vid_dir, "clip1.n2.eo1.mp4")}
    try:
        key, ldr = agent._splash_source({"server": ""})
        check("agent: standalone splash resolves video poster", key == poster and ldr() == b"poster-bytes")
    finally:
        agent.player_status = orig_ps

r_fd, w_fd = os.pipe()
os.write(w_fd, b"\x02")
os.close(w_fd)
ls = object.__new__(agent.LightSensor)
ls.fd = r_fd
orig_a_write = agent.os.write
agent.os.write = lambda fd, data: len(data)
try:
    ls.word(0x0C)
    check("agent: LightSensor short I2C read raises OSError", False)
except OSError:
    check("agent: LightSensor short I2C read raises OSError", True)
finally:
    agent.os.write = orig_a_write
    os.close(r_fd)

# 9. gallery-template/build.py RGBA+ICC alpha preservation & missing poster rebuild
gb = load_script("gallery_build", os.path.join(ROOT, "gallery-template", "build.py"))
with tempfile.TemporaryDirectory() as tmp:
    repo = os.path.join(tmp, "repo")
    out = os.path.join(tmp, "out")
    os.makedirs(os.path.join(repo, "images", "Album"))
    os.makedirs(os.path.join(repo, "videos", "Album"))
    # RGBA PNG with an embedded sRGB ICC profile: left half transparent white, right half opaque red
    im = Image.new("RGBA", (100, 100), (255, 255, 255, 0))
    for x in range(50, 100):
        for y in range(100):
            im.putpixel((x, y), (220, 20, 20, 255))
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    im.save(os.path.join(repo, "images", "Album", "alpha.png"), icc_profile=icc)
    json.dump({"image_duration": 120}, open(os.path.join(repo, "gallery.json"), "w"))
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=160x90:d=1",
                    "-r", "15", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    os.path.join(repo, "videos", "Album", "v.mp4")], check=True)
    rc = gb.main(repo, out)
    man = json.load(open(os.path.join(out, "manifest.json"), encoding="utf-8"))
    img_item = [i for i in man["items"] if i["type"] == "image"][0]
    vid_item = [i for i in man["items"] if i["type"] == "video"][0]
    res = Image.open(os.path.join(out, img_item["file"]))
    px_trans = res.getpixel((10, 50))
    px_opaque = res.getpixel((res.width - 10, 50))
    check("gallery-build: RGBA+ICC transparent pixels composite to black",
          rc == 0 and max(px_trans) < 10 and px_opaque[0] > 180)
    check("gallery-build: image_duration exported in manifest settings",
          man["settings"].get("image_duration") == 120)
    # remove poster and re-run: must rebuild instead of crashing with FileNotFoundError
    poster_path = os.path.join(out, vid_item["poster"])
    os.remove(poster_path)
    rc2 = gb.main(repo, out)
    check("gallery-build: missing video poster triggers rebuild", rc2 == 0 and os.path.exists(poster_path))

print("FAILED" if failed else "all ok")
sys.exit(1 if failed else 0)
