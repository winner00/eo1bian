#!/usr/bin/env python3
"""Unit tests, integration tests, and raw loopback wire-byte benchmark for EO1bian ntfy live-remote optimizations.

Run: python3 -I build/test_wire_ntfy.py
"""
import base64
import gzip
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import random
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

from PIL import Image, ImageDraw

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EO1_LIB = os.path.join(REPO, "overlay", "usr", "local", "lib", "eo1")
if EO1_LIB not in sys.path:
    sys.path.insert(0, EO1_LIB)


def load_mod(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


nr = load_mod("eo1_ntfyremote_wire", os.path.join(EO1_LIB, "ntfyremote.py"))
# eo1-ntfy-filter.py reads sys.argv[1:3] at import time
_saved_argv = sys.argv[:]
sys.argv = sys.argv[:1]
try:
    ntfy_filter = load_mod("eo1_ntfy_filter_wire", os.path.join(REPO, "ntfy", "eo1-ntfy-filter.py"))
finally:
    sys.argv = _saved_argv


def make_realistic_photo(path, seed, size=(1080, 1920)):
    """Generate a deterministic textured gallery JPEG so file_thumb() sizes match real photos."""
    rng = random.Random(seed)
    w, h = size
    # Build a 270x480 procedural painting/landscape and upscale with soft gradients + crisp details
    small = Image.new("RGB", (270, 480))
    px = small.load()
    r0, g0, b0 = rng.randint(20, 100), rng.randint(30, 120), rng.randint(50, 150)
    r1, g1, b1 = rng.randint(120, 230), rng.randint(90, 200), rng.randint(60, 180)
    for y in range(480):
        t = y / 479.0
        br = int(r0 + (r1 - r0) * t)
        bg = int(g0 + (g1 - g0) * t)
        bb = int(b0 + (b1 - b0) * t)
        for x in range(270):
            n = rng.randint(-18, 18)
            px[x, y] = (
                max(0, min(255, br + n + (x % 17) - 8)),
                max(0, min(255, bg + n + ((x + y) % 13) - 6)),
                max(0, min(255, bb + n + (y % 19) - 9)),
            )
    im = small.resize((w, h), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(im)
    for _ in range(35):
        x0 = rng.randint(0, w - 100)
        y0 = rng.randint(0, h - 100)
        x1 = x0 + rng.randint(40, 320)
        y1 = y0 + rng.randint(40, 320)
        col = (rng.randint(0, 255), rng.randint(0, 255), rng.randint(0, 255))
        draw.ellipse((x0, y0, x1, y1), fill=col, outline=(255, 255, 255), width=2)
    im.save(path, "JPEG", quality=88)


class _CountingSocket:
    """Wraps an accepted TCP socket to count exact raw wire bytes received from and sent to client."""

    def __init__(self, sock, stats, lock):
        self._sock = sock
        self._stats = stats
        self._lock = lock

    def recv(self, bufsize, flags=0):
        data = self._sock.recv(bufsize, flags)
        if data:
            with self._lock:
                self._stats["client_sent"] += len(data)
        return data

    def recv_into(self, buffer, nbytes=0, flags=0):
        n = self._sock.recv_into(buffer, nbytes, flags)
        if n:
            with self._lock:
                self._stats["client_sent"] += n
        return n

    def send(self, data, flags=0):
        n = self._sock.send(data, flags)
        if n:
            with self._lock:
                self._stats["client_recv"] += n
        return n

    def sendall(self, data, flags=0):
        self._sock.sendall(data, flags)
        with self._lock:
            self._stats["client_recv"] += len(data)

    def makefile(self, mode="r", buffering=None, *args, **kwargs):
        # SocketIO calls self.recv_into / self.send on this wrapper, counting every raw byte.
        return socketserver.socket.socket.makefile(self, mode, buffering, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._sock, name)


class WireNtfyServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, cfg, gzip_replies=True, close_after=None):
        self.cfg = cfg
        self.gzip_replies = gzip_replies
        self.close_after = close_after
        self.stats_lock = threading.Lock()
        self.stats = {"client_sent": 0, "client_recv": 0, "tcp_accepts": 0}
        self.publishes = []
        self.publish_event = threading.Event()
        self._req_count = 0
        super().__init__(("127.0.0.1", 0), _WireNtfyHandler)

    def get_request(self):
        sock, addr = super().get_request()
        with self.stats_lock:
            self.stats["tcp_accepts"] += 1
        return _CountingSocket(sock, self.stats, self.stats_lock), addr

    def reset_stats(self):
        with self.stats_lock:
            self.stats = {"client_sent": 0, "client_recv": 0, "tcp_accepts": 0}
            self.publishes.clear()
            self._req_count = 0
            self.publish_event.clear()


class _WireNtfyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ntfy-mock"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def do_PUT(self):
        srv = self.server
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b""
        filter_ok = ntfy_filter.eo1_message(body)
        unsealed = nr.unseal(srv.cfg, "s", body.decode("utf-8", errors="replace"))
        hdrs = {k.lower(): v for k, v in self.headers.items()}
        is_att = "filename" in hdrs

        with srv.stats_lock:
            srv._req_count += 1
            req_num = srv._req_count
            srv.publishes.append({
                "path": self.path,
                "headers": hdrs,
                "raw_body": body,
                "unsealed": unsealed,
                "filter_ok": filter_ok,
                "is_attachment": is_att,
            })
            srv.publish_event.set()

        # Realistic ntfy publish response JSON (ntfy echoes metadata + attachment descriptor or message)
        reply_obj = {
            "id": f"msg{req_num:08d}ab",
            "time": int(time.time()),
            "expires": int(time.time()) + 43200,
            "event": "message",
            "topic": self.path.lstrip("/"),
            "title": hdrs.get("title", "EO1"),
            "message": "You received a file: s.json" if is_att else body.decode("utf-8", errors="replace"),
        }
        if is_att:
            reply_obj["attachment"] = {
                "name": hdrs["filename"],
                "type": "application/json",
                "size": len(body),
                "expires": int(time.time()) + 43200,
                "url": f"http://127.0.0.1:{srv.server_port}/file/msg{req_num:08d}ab.json",
            }
        reply = json.dumps(reply_obj, separators=(",", ":")).encode()
        use_gzip = srv.gzip_replies and "gzip" in hdrs.get("accept-encoding", "") and len(reply) >= 512
        if use_gzip:
            reply = gzip.compress(reply, compresslevel=5)

        force_close = srv.close_after is not None and req_num == srv.close_after
        if force_close:
            self.close_connection = True

        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(reply)))
        if force_close:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(reply)


def make_albums(n=20):
    return [
        {"name": f"Gallery Album {i:02d}", "key": f"album-{i:02d}", "count": 10 + i, "source": "github"}
        for i in range(1, n + 1)
    ]


def reset_nr_state():
    nr._close_pub_conns()
    with nr._lock:
        nr._state["watch_until"] = 0.0
        nr._state["watch_mono"] = 0.0
        nr._state["nonces"] = {}
        nr._state["last_sig"] = None
        nr._state["last_albums_sig"] = None
        nr._state["last_pid"] = None
        nr._state["force_thumb"] = False
        nr._state["gen"] = 0
        nr._state["sheet"] = None
        nr._state["sent"] = []
    nr._kick.clear()


def wait_publishes(srv, count, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with srv.stats_lock:
            if len(srv.publishes) >= count:
                return True
        time.sleep(0.02)
    return False


class NtfyWireOptimizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._photo_dir = tempfile.TemporaryDirectory()
        cls.photos = []
        for i in range(1, 6):
            p = os.path.join(cls._photo_dir.name, f"pic{i}.jpg")
            make_realistic_photo(p, seed=100 + i)
            cls.photos.append(p)

    @classmethod
    def tearDownClass(cls):
        cls._photo_dir.cleanup()

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        reset_nr_state()
        self.cfg = {
            "server": "http://127.0.0.1:0",
            "topic": "eo1-" + nr.b64(b"testtopic123456789"),
            "key": nr.b64(b"0123456789abcdef0123456789abcdef"),
        }
        self.srv = WireNtfyServer(self.cfg)
        self.cfg["server"] = f"http://127.0.0.1:{self.srv.server_port}"
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()
        self.orig_player = nr.PLAYER
        nr.PLAYER = os.path.join(self.tmpdir.name, "nonexistent-player.json")

    def tearDown(self):
        nr.PLAYER = self.orig_player
        reset_nr_state()
        self.srv.shutdown()
        self.srv.server_close()
        self.tmpdir.cleanup()

    def _run_status_loop(self, state_box, shot_fn=None):
        stop = threading.Event()

        def api(cmd, raw=False, **params):
            if cmd == "status":
                return json.loads(json.dumps(state_box["st"]))
            return "ok"

        t = threading.Thread(target=nr.status_loop, args=(self.cfg, api, shot_fn or (lambda w: b""), stop), daemon=True)
        t.start()
        return stop, t

    def test_single_publish_on_new_local_picture(self):
        albums = make_albums(20)
        state_box = {
            "st": {
                "showing": {"id": "local-1", "title": "Sunset Over Alps", "showing": "image", "url": "file://" + self.photos[0]},
                "screenOn": True, "wanted": 180, "brightness": 180, "auto": False,
                "nightCap": 255, "version": "1.2.3",
                "albums": albums, "albumsOn": [], "interval": 300, "shuffle": True, "titles": False, "edges": "blur",
            }
        }
        stop, t = self._run_status_loop(state_box)
        try:
            nr.run_command(lambda *a, **k: "ok", {"c": "watch"})
            self.assertTrue(wait_publishes(self.srv, 1))
            time.sleep(0.35)  # verify no 2nd publish happens
            self.assertEqual(len(self.srv.publishes), 1)
            pub = self.srv.publishes[0]
            self.assertTrue(pub["filter_ok"], "sealed message must pass eo1-ntfy-filter")
            obj = pub["unsealed"]
            self.assertEqual(obj["id"], "local-1")
            self.assertEqual(len(obj["albums"]), 20)
            self.assertTrue(obj.get("thumb"))
            self.assertNotIn("nightCap", obj)
            self.assertNotIn("version", obj)
            raw_thumb = base64.b64decode(obj["thumb"])
            with Image.open(io.BytesIO(raw_thumb)) as im:
                self.assertLessEqual(im.width, 200)
                self.assertTrue(im.info.get("progressive"))
        finally:
            stop.set()
            nr._kick.set()
            t.join(timeout=2)

    def test_two_step_publish_on_slow_screenshot_fallback_omits_albums_on_second(self):
        albums = make_albums(10)
        state_box = {
            "st": {
                "showing": {"id": "web-1", "title": "Remote Art", "showing": "image", "url": "https://example.com/art.jpg"},
                "screenOn": True, "wanted": 180, "brightness": 180, "auto": False,
                "albums": albums, "albumsOn": [], "interval": 300, "shuffle": True, "titles": False, "edges": "blur",
            }
        }
        buf = io.BytesIO()
        Image.new("RGB", (200, 355), (90, 120, 160)).save(buf, "JPEG", quality=68)
        shot_bytes = buf.getvalue()
        shot_widths = []

        def fake_shot(w):
            shot_widths.append(w)
            return shot_bytes

        stop, t = self._run_status_loop(state_box, shot_fn=fake_shot)
        try:
            nr.run_command(lambda *a, **k: "ok", {"c": "watch"})
            self.assertTrue(wait_publishes(self.srv, 2, timeout=4.0))
            self.assertEqual(len(self.srv.publishes), 2)
            p1, p2 = self.srv.publishes[0], self.srv.publishes[1]
            self.assertTrue(p1["filter_ok"] and p2["filter_ok"])
            self.assertIn("albums", p1["unsealed"])
            self.assertFalse(p1["unsealed"].get("thumb"))
            self.assertNotIn("albums", p2["unsealed"])
            self.assertEqual(base64.b64decode(p2["unsealed"]["thumb"]), shot_bytes)
            self.assertEqual(shot_widths, [200])
        finally:
            stop.set()
            nr._kick.set()
            t.join(timeout=2)

    def test_omit_unchanged_albums_and_reinclude_on_change_or_watch(self):
        albums = make_albums(20)
        state_box = {
            "st": {
                "showing": {"id": "local-1", "title": "Pic 1", "showing": "image", "url": "file://" + self.photos[0]},
                "screenOn": True, "wanted": 180, "brightness": 180, "auto": False,
                "albums": albums, "albumsOn": [], "interval": 300, "shuffle": True, "titles": False, "edges": "blur",
            }
        }
        stop, t = self._run_status_loop(state_box)
        try:
            # 1. Initial watch -> includes albums
            nr.run_command(lambda *a, **k: "ok", {"c": "watch"})
            self.assertTrue(wait_publishes(self.srv, 1))
            self.assertIn("albums", self.srv.publishes[0]["unsealed"])

            # 2. Brightness tweak -> albums unchanged, MUST be omitted
            state_box["st"]["wanted"] = 200
            nr._kick.set()
            self.assertTrue(wait_publishes(self.srv, 2))
            self.assertNotIn("albums", self.srv.publishes[1]["unsealed"])

            # 3. albumsOn changes -> albums MUST be included
            state_box["st"]["albumsOn"] = ["album-01"]
            nr._kick.set()
            self.assertTrue(wait_publishes(self.srv, 3))
            self.assertIn("albums", self.srv.publishes[2]["unsealed"])
            self.assertEqual(self.srv.publishes[2]["unsealed"]["albumsOn"], ["album-01"])

            # 4. Another brightness tweak -> albums omitted again
            state_box["st"]["wanted"] = 140
            nr._kick.set()
            self.assertTrue(wait_publishes(self.srv, 4))
            self.assertNotIn("albums", self.srv.publishes[3]["unsealed"])

            # 5. Non-keepalive watch (fresh phone / reconnect) -> albums re-included
            nr.run_command(lambda *a, **k: "ok", {"c": "watch"})
            self.assertTrue(wait_publishes(self.srv, 5))
            self.assertIn("albums", self.srv.publishes[4]["unsealed"])
        finally:
            stop.set()
            nr._kick.set()
            t.join(timeout=2)

    def test_single_shot_thumb_preserves_sent_cache(self):
        albums = make_albums(5)
        state_box = {
            "st": {
                "showing": {"id": "local-1", "title": "Pic 1", "showing": "image", "url": "file://" + self.photos[0]},
                "screenOn": True, "wanted": 180, "brightness": 180, "auto": False,
                "albums": albums, "albumsOn": [], "interval": 300, "shuffle": True, "titles": False, "edges": "blur",
            }
        }
        # Pre-populate 50 previously sent IDs including local-1 and local-2
        with nr._lock:
            nr._state["sent"] = [f"local-{i}" for i in range(1, 51)]

        stop, t = self._run_status_loop(state_box)
        try:
            # 1. Watch while local-1 already in sent -> no thumb sent
            nr.run_command(lambda *a, **k: "ok", {"c": "watch"})
            self.assertTrue(wait_publishes(self.srv, 1))
            self.assertFalse(self.srv.publishes[0]["unsealed"].get("thumb"))
            # Wait for status_loop to commit last_pid before sending thumb
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and nr._state.get("last_pid") != "local-1":
                time.sleep(0.01)

            # 2. Second phone requests {c: "thumb"} -> sends local-1 thumb WITHOUT wiping the other 49 IDs
            nr.run_command(lambda *a, **k: "ok", {"c": "thumb"})
            self.assertTrue(wait_publishes(self.srv, 2))
            self.assertTrue(self.srv.publishes[1]["unsealed"].get("thumb"))
            self.assertNotIn("albums", self.srv.publishes[1]["unsealed"])
            # Wait for status_loop to finish post-publish state commit
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and nr._state.get("force_thumb"):
                time.sleep(0.01)
            with nr._lock:
                self.assertIn("local-1", nr._state["sent"])
                self.assertIn("local-2", nr._state["sent"])
                self.assertEqual(len(nr._state["sent"]), 50)
                self.assertFalse(nr._state["force_thumb"])

            # 3. Flip to previously-seen local-2 -> NO thumb re-sent because sent cache stayed intact!
            state_box["st"]["showing"] = {
                "id": "local-2", "title": "Pic 2", "showing": "image", "url": "file://" + self.photos[1]
            }
            nr._kick.set()
            self.assertTrue(wait_publishes(self.srv, 3))
            self.assertFalse(self.srv.publishes[2]["unsealed"].get("thumb"))
        finally:
            stop.set()
            nr._kick.set()
            t.join(timeout=2)

    def test_silent_watch_keepalive_vs_full_watch(self):
        state_box = {
            "st": {
                "showing": {"id": "local-1", "title": "Pic 1", "showing": "image", "url": "file://" + self.photos[0]},
                "screenOn": True, "wanted": 180, "brightness": 180, "auto": False,
                "albums": make_albums(5), "albumsOn": [], "interval": 300, "shuffle": True, "titles": False, "edges": "blur",
            }
        }
        stop, t = self._run_status_loop(state_box)
        try:
            # Initial watch -> 1 publish
            nr.run_command(lambda *a, **k: "ok", {"c": "watch"})
            self.assertTrue(wait_publishes(self.srv, 1))
            first_mono = nr._state["watch_mono"]

            # Keepalive watch -> extends window, 0 publishes
            time.sleep(0.05)
            res = nr.run_command(lambda *a, **k: "ok", {"c": "watch", "keepalive": True})
            self.assertEqual(res, "watching")
            self.assertGreater(nr._state["watch_mono"], first_mono)
            time.sleep(0.35)
            self.assertEqual(len(self.srv.publishes), 1)

            # Non-keepalive watch (upstream compat) -> publishes again with albums
            nr.run_command(lambda *a, **k: "ok", {"c": "watch"})
            self.assertTrue(wait_publishes(self.srv, 2))
            self.assertIn("albums", self.srv.publishes[1]["unsealed"])
        finally:
            stop.set()
            nr._kick.set()
            t.join(timeout=2)

    def test_persistent_keepalive_connection_reuse_and_reconnect(self):
        # 5 sequential publishes must reuse 1 TCP connection
        for i in range(5):
            nr.publish(self.cfg, "s", {"id": f"local-{i}", "ts": int(time.time() * 1000)})
        self.assertEqual(self.srv.stats["tcp_accepts"], 1)
        self.assertEqual(len(self.srv.publishes), 5)
        for p in self.srv.publishes:
            self.assertTrue(p["filter_ok"])
            self.assertEqual(p["headers"].get("connection"), "keep-alive")
            self.assertIn("gzip", p["headers"].get("accept-encoding", ""))
            self.assertNotIn("content-encoding", p["headers"])

        # Simulate server dropping idle keep-alive socket on the wire before publish #6
        with nr._pub_lock:
            for conn in nr._pub_conns.values():
                if conn.sock:
                    conn.sock.close()
        nr.publish(self.cfg, "s", {"id": "local-reconnected", "ts": int(time.time() * 1000)})
        self.assertEqual(self.srv.stats["tcp_accepts"], 2)
        self.assertEqual(len(self.srv.publishes), 6)
        self.assertEqual(self.srv.publishes[-1]["unsealed"]["id"], "local-reconnected")

    def test_compact_seal_inline_cutoff_and_file_thumb(self):
        sealed = nr.seal(self.cfg, "s", {"id": "local-1", "title": "Hello"})
        self.assertNotIn(": ", sealed)
        self.assertNotIn(", ", sealed)
        self.assertTrue(ntfy_filter.eo1_message(sealed.encode()))
        self.assertEqual(nr.unseal(self.cfg, "s", sealed), {"id": "local-1", "title": "Hello"})

        # Inline cutoff raised to 3900 B: a ~3700 B sealed payload must stay inline (no Filename header)
        # 2650 B plaintext -> ~3534 B base64 ct -> ~3650 B sealed envelope (< 3900, > 3500)
        nr.publish(self.cfg, "s", {"id": "inline-test", "pad": "x" * 2650})
        self.assertGreater(len(self.srv.publishes[-1]["raw_body"]), 3500)
        self.assertLessEqual(len(self.srv.publishes[-1]["raw_body"]), 3900)
        self.assertFalse(self.srv.publishes[-1]["is_attachment"])

        # > 3900 B sealed payload must become an attachment
        nr.publish(self.cfg, "s", {"id": "attach-test", "pad": "x" * 3100})
        self.assertGreater(len(self.srv.publishes[-1]["raw_body"]), 3900)
        self.assertTrue(self.srv.publishes[-1]["is_attachment"])

        # Optimized file_thumb() vs baseline 240px Q72 non-progressive
        opt_thumb = nr.file_thumb({"url": "file://" + self.photos[0]})
        with Image.open(self.photos[0]) as src:
            src.draft("RGB", (240, 480))
            im = src.convert("RGB")
        im.thumbnail((240, 480))
        b = io.BytesIO()
        im.save(b, "JPEG", quality=72)
        base_thumb = b.getvalue()
        self.assertLess(len(opt_thumb), len(base_thumb) * 0.78)

    def test_remote_html_nginx_and_icon_optimizations(self):
        html_path = os.path.join(REPO, "remote", "index.html")
        with open(html_path, encoding="utf-8") as f:
            html = f.read()
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        self.assertEqual(len(scripts), 1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(scripts[0])
            js_path = f.name
        try:
            r = subprocess.run(["node", "--check", js_path], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        finally:
            os.remove(js_path)

        # Verify all $('id') targets exist in DOM
        ids = set(re.findall(r"""\bid=["']([^"']+)["']""", html))
        refs = set(re.findall(r"""\$\(["']([^"']+)["']\)""", scripts[0]))
        self.assertEqual(refs - ids, set())

        # Verify client optimizations present
        self.assertIn("liveSheetCache", scripts[0])
        self.assertIn("var(--sheet)", html)
        self.assertIn("--sheet", scripts[0])
        self.assertIn("keepalive: true", scripts[0])
        self.assertIn("lastWatchAt", scripts[0])
        self.assertIn("600000", scripts[0])

        # Verify quantized icon.png
        icon_path = os.path.join(REPO, "remote", "icon.png")
        icon_bytes = os.path.getsize(icon_path)
        self.assertLess(icon_bytes, 8000)
        with Image.open(icon_path) as im:
            self.assertEqual(im.size, (512, 512))
            self.assertEqual(im.mode, "P")

        # Verify nginx-ntfy.conf gzip settings
        with open(os.path.join(REPO, "ntfy", "nginx-ntfy.conf"), encoding="utf-8") as f:
            nginx = f.read()
        self.assertIn("gzip on;", nginx)
        self.assertIn("gzip_proxied any;", nginx)
        self.assertIn("gzip_min_length 512;", nginx)
        self.assertIn("application/json text/plain application/octet-stream", nginx)
        self.assertIn("gzip off;", nginx)


def _baseline_seal(c, direction, obj):
    """Pre-optimization seal() without outer compact separators."""
    ke, km = nr.keys(c)
    iv = os.urandom(16)
    ct = nr._ctr(ke, iv, json.dumps(obj, separators=(",", ":")).encode())
    mac = nr.hmac.new(km, direction.encode() + b"|" + iv + ct, nr.hashlib.sha256).digest()
    return json.dumps({"v": 1, "iv": nr.b64(iv), "ct": nr.b64(ct), "mac": nr.b64(mac)})


def _baseline_file_thumb(path):
    """Pre-optimization file_thumb(): 240px width, quality=72, non-progressive, no optimize."""
    with Image.open(path) as src:
        src.draft("RGB", (240, 480))
        im = src.convert("RGB")
    im.thumbnail((240, 480))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=72)
    return buf.getvalue()


def _baseline_publish(c, direction, obj):
    """Pre-optimization publish(): urllib.request.urlopen (new TCP conn each call), 3500B cutoff, no Accept-Encoding."""
    body = _baseline_seal(c, direction, obj).encode()
    headers = {"Cache": "yes", "Title": "EO1", **nr.auth(c)}
    if len(body) > 3500:
        headers["Filename"] = "s.json"
    req = urllib.request.Request("%s/%s-s" % (c["server"], c["topic"]), data=body, method="PUT", headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def _estimate_phone_downstream_bytes(publishes, gzip_attachments):
    """Compute realistic phone downstream bytes (SSE event + attachment GET if Filename set)."""
    total = 0
    for p in publishes:
        body = p["raw_body"]
        if p["is_attachment"]:
            # SSE notification carrying attachment metadata (~360 B) + GET /file/... request (~260 B)
            # + HTTP response headers (~280 B) + attachment body (raw or gzip-compressed by nginx)
            wire_body = len(gzip.compress(body, compresslevel=5)) if gzip_attachments else len(body)
            total += 360 + 260 + 280 + wire_body
        else:
            # Inline SSE event: "data: {...}\n\n" (~210 B envelope + body)
            total += 210 + len(body)
    return total


def run_20min_session_benchmark():
    """Measure exact raw loopback wire bytes for a realistic 20-minute remote-watching session:
      - 20-album list
      - initial watch (pic 1)
      - 5 picture flips (pics 2, 3, 4, 5, then revisit pic 2)
      - 4 brightness / screen / display tweaks
      - 5 watch renewals (every 4 minutes over 20 minutes)
      - 1 second-phone {c: "thumb"} request followed by revisiting pic 3
    """
    with tempfile.TemporaryDirectory() as tmp:
        photos = []
        for i in range(1, 6):
            p = os.path.join(tmp, f"photo{i}.jpg")
            make_realistic_photo(p, seed=200 + i)
            photos.append(p)
        albums = make_albums(20)
        cfg = {
            "server": "http://127.0.0.1:0",
            "topic": "eo1-" + nr.b64(b"benchtopic12345678"),
            "key": nr.b64(b"fedcba9876543210fedcba9876543210"),
        }

        # --- BASELINE SESSION (real loopback WireNtfyServer, gzip off on server) ---
        srv_base = WireNtfyServer(cfg, gzip_replies=False)
        cfg_base = dict(cfg, server=f"http://127.0.0.1:{srv_base.server_port}")
        t_base = threading.Thread(target=srv_base.serve_forever, daemon=True)
        t_base.start()
        try:
            sent_base = []

            def base_info(idx, wanted=180, auto=False, titles=False, screen_on=True):
                return {
                    "id": f"local-{idx}", "title": f"Artwork Number {idx}", "type": "image",
                    "screenOn": screen_on, "brightness": wanted, "nightCap": 255, "auto": auto,
                    "version": "2026.11", "albums": albums, "albumsOn": [], "interval": 300,
                    "shuffle": True, "titles": titles, "edges": "blur",
                }

            def base_emit(idx, wanted=180, auto=False, titles=False, screen_on=True):
                info = base_info(idx, wanted, auto, titles, screen_on)
                _baseline_publish(cfg_base, "s", dict(info, ts=int(time.time() * 1000), thumb=None))
                pid = info["id"]
                if pid not in sent_base and screen_on:
                    tb = base64.b64encode(_baseline_file_thumb(photos[idx - 1])).decode()
                    _baseline_publish(cfg_base, "s", dict(info, ts=int(time.time() * 1000), thumb=tb))
                    sent_base.append(pid)

            # Initial watch (pic 1)
            base_emit(1)
            # 5 picture flips: 2, 3, 4, 5, revisit 2
            for idx in (2, 3, 4, 5, 2):
                base_emit(idx)
            # 4 brightness/screen/display tweaks while on pic 2
            base_emit(2, wanted=150)
            base_emit(2, wanted=210)
            base_emit(2, wanted=210, auto=True)
            base_emit(2, wanted=210, auto=True, titles=True)
            # 5 watch renewals (every 4 min): baseline clears last_sig and re-publishes full info + 20 albums!
            for _ in range(5):
                base_emit(2, wanted=210, auto=True, titles=True)
            # 1 second-phone thumb request: baseline wipes sent_base = [] -> resends pic 2 thumb, AND then revisiting pic 3 resends pic 3 thumb!
            sent_base.clear()
            base_emit(2, wanted=210, auto=True, titles=True)
            base_emit(3, wanted=210, auto=True, titles=True)

            base_stats = dict(srv_base.stats)
            base_pubs = list(srv_base.publishes)
        finally:
            srv_base.shutdown()
            srv_base.server_close()

        # --- OPTIMIZED SESSION (real ntfyremote.status_loop + run_command over real loopback WireNtfyServer) ---
        reset_nr_state()
        orig_player = nr.PLAYER
        nr.PLAYER = os.path.join(tmp, "nonexistent-player.json")
        srv_opt = WireNtfyServer(cfg, gzip_replies=True)
        cfg_opt = dict(cfg, server=f"http://127.0.0.1:{srv_opt.server_port}")
        t_opt = threading.Thread(target=srv_opt.serve_forever, daemon=True)
        t_opt.start()
        stop = threading.Event()
        state_box = {
            "st": {
                "showing": {"id": "local-1", "title": "Artwork Number 1", "showing": "image", "url": "file://" + photos[0]},
                "screenOn": True, "wanted": 180, "brightness": 180, "auto": False,
                "nightCap": 255, "version": "2026.11", "albums": albums, "albumsOn": [],
                "interval": 300, "shuffle": True, "titles": False, "edges": "blur",
            }
        }

        def api(cmd, raw=False, **params):
            if cmd == "status":
                return json.loads(json.dumps(state_box["st"]))
            return "ok"

        loop_t = threading.Thread(target=nr.status_loop, args=(cfg_opt, api, lambda w: b"", stop), daemon=True)
        loop_t.start()
        try:
            expected = 0

            def expect_next(delta=1):
                nonlocal expected
                expected += delta
                assert wait_publishes(srv_opt, expected, timeout=5.0), f"timed out waiting for {expected} publishes"

            # Initial watch (pic 1)
            nr.run_command(api, {"c": "watch"})
            expect_next(1)

            # 5 picture flips: 2, 3, 4, 5, revisit 2
            for idx in (2, 3, 4, 5, 2):
                state_box["st"]["showing"] = {
                    "id": f"local-{idx}", "title": f"Artwork Number {idx}",
                    "showing": "image", "url": "file://" + photos[idx - 1],
                }
                nr._kick.set()
                expect_next(1)

            # 4 brightness/display tweaks while on pic 2
            for patch in (
                {"wanted": 150, "brightness": 150},
                {"wanted": 210, "brightness": 210},
                {"auto": True},
                {"titles": True},
            ):
                state_box["st"].update(patch)
                nr._kick.set()
                expect_next(1)

            # 5 watch renewals with keepalive: true -> 0 publishes!
            for _ in range(5):
                nr.run_command(api, {"c": "watch", "keepalive": True})
            time.sleep(0.25)

            # 1 second-phone thumb request -> single-shot resend of pic 2 ONLY
            nr.run_command(api, {"c": "thumb"})
            expect_next(1)

            # Revisit pic 3 -> already in sent cache, so metadata-only publish (no thumb)!
            state_box["st"]["showing"] = {
                "id": "local-3", "title": "Artwork Number 3",
                "showing": "image", "url": "file://" + photos[2],
            }
            nr._kick.set()
            expect_next(1)

            opt_stats = dict(srv_opt.stats)
            opt_pubs = list(srv_opt.publishes)
        finally:
            stop.set()
            nr._kick.set()
            loop_t.join(timeout=2)
            nr.PLAYER = orig_player
            reset_nr_state()
            srv_opt.shutdown()
            srv_opt.server_close()

    base_eo1_total = base_stats["client_sent"] + base_stats["client_recv"]
    opt_eo1_total = opt_stats["client_sent"] + opt_stats["client_recv"]
    base_phone = _estimate_phone_downstream_bytes(base_pubs, gzip_attachments=False)
    opt_phone = _estimate_phone_downstream_bytes(opt_pubs, gzip_attachments=True)
    base_all = base_eo1_total + base_phone
    opt_all = opt_eo1_total + opt_phone

    return {
        "baseline": {
            "publishes": len(base_pubs),
            "attachments": sum(1 for p in base_pubs if p["is_attachment"]),
            "tcp_conns": base_stats["tcp_accepts"],
            "eo1_sent": base_stats["client_sent"],
            "eo1_recv": base_stats["client_recv"],
            "eo1_total": base_eo1_total,
            "phone_down": base_phone,
            "all_total": base_all,
        },
        "optimized": {
            "publishes": len(opt_pubs),
            "attachments": sum(1 for p in opt_pubs if p["is_attachment"]),
            "tcp_conns": opt_stats["tcp_accepts"],
            "eo1_sent": opt_stats["client_sent"],
            "eo1_recv": opt_stats["client_recv"],
            "eo1_total": opt_eo1_total,
            "phone_down": opt_phone,
            "all_total": opt_all,
        },
    }


class NtfyWireBenchmarkTest(unittest.TestCase):
    def test_20min_session_wire_byte_reduction(self):
        res = run_20min_session_benchmark()
        b, o = res["baseline"], res["optimized"]
        eo1_pct = (1.0 - o["eo1_total"] / b["eo1_total"]) * 100.0
        sent_pct = (1.0 - o["eo1_sent"] / b["eo1_sent"]) * 100.0
        recv_pct = (1.0 - o["eo1_recv"] / b["eo1_recv"]) * 100.0
        all_pct = (1.0 - o["all_total"] / b["all_total"]) * 100.0

        print("\n=== 20-Minute Live Remote Session Wire Benchmark (real loopback sockets) ===")
        print(f"Publishes      : {b['publishes']:>7} -> {o['publishes']:>7} ({(1 - o['publishes']/b['publishes'])*100:5.1f}% fewer)")
        print(f"Attachments    : {b['attachments']:>7} -> {o['attachments']:>7}")
        print(f"TCP connects   : {b['tcp_conns']:>7} -> {o['tcp_conns']:>7} ({(1 - o['tcp_conns']/b['tcp_conns'])*100:5.1f}% fewer)")
        print(f"EO1 sent       : {b['eo1_sent']:>7,} B -> {o['eo1_sent']:>7,} B ({sent_pct:5.1f}% reduction)")
        print(f"EO1 received   : {b['eo1_recv']:>7,} B -> {o['eo1_recv']:>7,} B ({recv_pct:5.1f}% reduction)")
        print(f"EO1 total      : {b['eo1_total']:>7,} B -> {o['eo1_total']:>7,} B ({eo1_pct:5.1f}% reduction)")
        print(f"Phone down     : {b['phone_down']:>7,} B -> {o['phone_down']:>7,} B ({(1 - o['phone_down']/b['phone_down'])*100:5.1f}% reduction)")
        print(f"Session total  : {b['all_total']:>7,} B -> {o['all_total']:>7,} B ({all_pct:5.1f}% reduction)")

        self.assertEqual(o["tcp_conns"], 1)
        self.assertGreater(b["tcp_conns"], 15)
        self.assertGreater(eo1_pct, 50.0)
        self.assertGreater(all_pct, 50.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
