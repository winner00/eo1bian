#!/usr/bin/env python3
"""Wire-byte optimization tests and loopback socket benchmarks for:
  - overlay/usr/local/lib/eo1/player-layers.py (_cur_img cache, HTTP/1.1 Keep-Alive + gzip)
  - overlay/usr/local/lib/eo1/player.py (screen_off pause, video_poster reuse, Keep-Alive + gzip)
  - overlay/usr/local/bin/eo1-update (gzip + ETag / If-None-Match 304 cache)
  - overlay/usr/local/bin/eo1-netwatch (HEAD -sI gateway probe + --compressed /healthz)

Run: python3 build/test_wire_bg.py
"""
import gzip
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(REPO, "overlay", "usr", "local", "lib", "eo1")
BIN = os.path.join(REPO, "overlay", "usr", "local", "bin")


def load_mod(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


pl_mod = load_mod("wire_player_layers", os.path.join(LIB, "player-layers.py"))
pc_mod = load_mod("wire_player_classic", os.path.join(LIB, "player.py"))
upd_mod = load_mod("wire_eo1_update", os.path.join(BIN, "eo1-update"))


class WireCounter:
    """Thread-safe counter for raw wire bytes observed on server sockets."""

    def __init__(self):
        self._cond = threading.Condition()
        self.reset()

    def reset(self):
        with self._cond:
            self.client_sent = 0
            self.client_recv = 0
            self.tcp_conns = 0
            self.http_reqs = 0
            self.done_reqs = 0

    def add_sent(self, n):
        with self._cond:
            self.client_sent += n

    def add_recv(self, n):
        with self._cond:
            self.client_recv += n

    def add_conn(self):
        with self._cond:
            self.tcp_conns += 1

    def add_req(self):
        with self._cond:
            self.http_reqs += 1

    def mark_done(self):
        with self._cond:
            self.done_reqs += 1
            self._cond.notify_all()

    def wait_done(self, expected, timeout=2.0):
        with self._cond:
            self._cond.wait_for(lambda: self.done_reqs >= expected, timeout=timeout)

    @property
    def total(self):
        return self.client_sent + self.client_recv


class CountingSocket:
    """Proxy around a connected socket that measures exact raw bytes read/written."""

    def __init__(self, sock, counter):
        self._sock = sock
        self._counter = counter

    def recv(self, bufsize, flags=0):
        data = self._sock.recv(bufsize, flags)
        if data:
            self._counter.add_sent(len(data))
        return data

    def recv_into(self, buffer, nbytes=0, flags=0):
        n = self._sock.recv_into(buffer, nbytes, flags)
        if n:
            self._counter.add_sent(n)
        return n

    def send(self, data, flags=0):
        n = self._sock.send(data, flags)
        if n:
            self._counter.add_recv(n)
        return n

    def sendall(self, data, flags=0):
        view = memoryview(data)
        self._sock.sendall(view, flags)
        self._counter.add_recv(view.nbytes)

    def makefile(self, mode="r", buffering=-1, *, encoding=None, errors=None, newline=None):
        raw = socket.SocketIO(self, mode)
        if buffering < 0:
            buffering = io.DEFAULT_BUFFER_SIZE
        if buffering == 0:
            return raw
        if "r" in mode and "w" in mode:
            buf = io.BufferedRWPair(raw, raw, buffering)
        elif "r" in mode:
            buf = io.BufferedReader(raw, buffering)
        else:
            buf = io.BufferedWriter(raw, buffering)
        if "b" in mode:
            return buf
        return io.TextIOWrapper(buf, encoding, errors, newline)

    def __getattr__(self, name):
        return getattr(self._sock, name)


class CountingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, handler_cls):
        self.counter = WireCounter()
        super().__init__(("127.0.0.1", 0), handler_cls)

    def get_request(self):
        conn, addr = super().get_request()
        self.counter.add_conn()
        return CountingSocket(conn, self.counter), addr


def start_server(handler_cls):
    srv = CountingHTTPServer(handler_cls)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def make_jpeg(size=(800, 1200), target_min_bytes=500_000):
    """Build a valid JPEG of roughly 500 KB (seeded pseudo-noise so JPEG doesn't crush to 5 KB)."""
    w, h = size
    # Deterministic RGB noise block tiled/stretched to hit realistic JPEG size fast
    raw = bytearray(w * h * 3)
    x = 0x12345678
    # Fill 64x64 noise tile and repeat with slight offset to keep generation fast (<50 ms)
    tile_w, tile_h = 256, 256
    tile = bytearray(tile_w * tile_h * 3)
    for i in range(0, len(tile), 3):
        x = (1103515245 * x + 12345) & 0x7FFFFFFF
        tile[i] = (x >> 16) & 0xFF
        tile[i + 1] = (x >> 8) & 0xFF
        tile[i + 2] = x & 0xFF
    tile_im = Image.frombytes("RGB", (tile_w, tile_h), bytes(tile))
    im = Image.new("RGB", (w, h))
    for yy in range(0, h, tile_h):
        for xx in range(0, w, tile_w):
            im.paste(tile_im, (xx, yy))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=92)
    data = buf.getvalue()
    if len(data) < target_min_bytes:
        # Pad with a valid JPEG COM comment segment before EOI so PIL decodes cleanly at >=500 KB
        pad_needed = target_min_bytes - len(data)
        chunks = []
        while pad_needed > 0:
            chunk = min(pad_needed, 60000)
            chunks.append(b"\xff\xfe" + (chunk + 2).to_bytes(2, "big") + (b"X" * chunk))
            pad_needed -= chunk
        data = data[:-2] + b"".join(chunks) + data[-2:]
    return data


BENCHMARKS = []


def record_bench(name, base_sent, base_recv, opt_sent, opt_recv, extra=""):
    base_tot = base_sent + base_recv
    opt_tot = opt_sent + opt_recv
    pct = (1.0 - opt_tot / base_tot) * 100.0 if base_tot else 0.0
    BENCHMARKS.append((name, base_sent, base_recv, base_tot, opt_sent, opt_recv, opt_tot, pct, extra))


class PlayerLayersCurImgCacheTests(unittest.TestCase):
    def test_clock_ticks_reuse_cur_img_cache_and_cut_wire_bytes(self):
        jpeg_bytes = make_jpeg(size=(512, 512), target_min_bytes=500_000)
        self.assertGreaterEqual(len(jpeg_bytes), 500_000)

        class ImgHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.server.counter.add_req()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpeg_bytes)))
                self.end_headers()
                self.wfile.write(jpeg_bytes)
                self.wfile.flush()
                self.server.counter.mark_done()

        srv, base = start_server(ImgHandler)
        try:
            # --- Baseline: 60 corner-clock redraws re-fetching over HTTP every tick (old behavior) ---
            srv.counter.reset()
            for _ in range(60):
                with urllib.request.urlopen(base + "/img/art1.jpg", timeout=5) as r:
                    _ = r.read()
            srv.counter.wait_done(60)
            base_sent, base_recv, base_reqs = srv.counter.client_sent, srv.counter.client_recv, srv.counter.http_reqs
            self.assertEqual(base_reqs, 60)

            # --- Optimized: Player.apply() across 60 minute ticks with _cur_img cache ---
            srv.counter.reset()
            p = object.__new__(pl_mod.Player)
            p.base = base
            p.key = None
            p._base_key = None
            p.pre = {}
            p.pre_busy = None
            p.pre_lock = threading.Lock()
            p.black = Image.new("RGB", (16, 16))
            p.last_status = {}
            p.paused = None
            shown = []

            class FakePanel:
                def effective_rotate(self):
                    return 270

                def to_panel(self, im, **kw):
                    return im

                def show(self, im, fade):
                    shown.append(fade)
                    return True

            p.panel = FakePanel()
            p.status = lambda **kw: None
            p.image = lambda data, title=None, item=None: data

            st = {
                "item": {"id": "art-1", "type": "image", "url": "/img/art1.jpg", "title": "Night Watch"},
                "transition": 2.0,
                "blank": False,
            }
            with mock.patch.object(pl_mod, "display_settings", return_value={"clock": "top-right"}):
                for minute in range(60):
                    hhmm = f"12:{minute:02d}"
                    with mock.patch.object(pl_mod.time, "strftime", return_value=hhmm):
                        p.apply(st)

            srv.counter.wait_done(1)
            opt_sent, opt_recv, opt_reqs = srv.counter.client_sent, srv.counter.client_recv, srv.counter.http_reqs
            self.assertEqual(opt_reqs, 1, "60 minute ticks must only fetch the 500 KB JPEG once")
            self.assertEqual(len(shown), 60, "Panel must still redraw all 60 clock ticks")
            self.assertEqual(shown[0], 2.0)
            self.assertTrue(all(f == 0.0 for f in shown[1:]), "Clock ticks must skip cross-fade")
            self.assertIsNotNone(p._cur_img)
            self.assertEqual(p._cur_img[0], "/img/art1.jpg")

            # prefetch() of same URL as _cur_img must be a no-op
            p.prefetch({"type": "image", "url": "/img/art1.jpg"})
            self.assertEqual(srv.counter.http_reqs, 1)

            # blank clears _cur_img
            p.apply({"blank": True, "transition": 1.0})
            self.assertIsNone(p._cur_img)

            # file:// clears _cur_img and reads local file
            p._cur_img = ("/img/art1.jpg", b"cached")
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(b"local-jpeg")
                tpath = tf.name
            try:
                self.assertEqual(p.fetch("file://" + tpath), b"local-jpeg")
                self.assertIsNone(p._cur_img)
            finally:
                os.unlink(tpath)

            p._close_http()
            record_bench(
                "player-layers: 60 clock ticks (500KB JPEG)",
                base_sent, base_recv, opt_sent, opt_recv,
                extra=f"reqs {base_reqs}->{opt_reqs}",
            )
            self.assertGreater((1.0 - (opt_sent + opt_recv) / (base_sent + base_recv)) * 100.0, 98.0)
        finally:
            srv.shutdown()
            srv.server_close()


class KeepAliveAndGzipPollingTests(unittest.TestCase):
    def _make_state_payload(self):
        return json.dumps({
            "item": {
                "id": "artwork-42",
                "type": "image",
                "title": "A Sunday Afternoon on the Island of La Grande Jatte",
                "artist": "Georges Seurat",
                "album": "Post-Impressionism Masterpieces",
                "url": "/media/variants/artwork-42-1080x1920.jpg",
                "fit": "auto",
                "width": 1080,
                "height": 1920,
                "created_at": "2026-01-15T10:30:00Z",
                "tags": ["painting", "museum", "classic", "pointillism", "landscape"],
            },
            "next": {
                "id": "artwork-43",
                "type": "image",
                "title": "The Starry Night Over Saint-Remy-de-Provence",
                "artist": "Vincent van Gogh",
                "album": "Post-Impressionism Masterpieces",
                "url": "/media/variants/artwork-43-1080x1920.jpg",
                "fit": "contain",
            },
            "transition": 3.0,
            "poll_ms": 5000,
            "remaining_ms": 48000,
            "blank": False,
            "frame": {
                "name": "Living Room EO1",
                "orientation": "portrait",
                "playlist": "Evening Classics",
                "playlist_count": 124,
                "shuffle": True,
                "caption": "placard",
            },
        }).encode("utf-8")

    def test_keepalive_and_gzip_for_both_players_and_edge_cases(self):
        payload = self._make_state_payload()
        gz_payload = gzip.compress(payload)
        seen_headers = []
        force_close_once = [False]

        class PollHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.server.counter.add_req()
                seen_headers.append((self.path, dict(self.headers.items())))
                if self.path == "/drop-once" and force_close_once[0]:
                    force_close_once[0] = False
                    self.close_connection = True
                    # Abruptly drop socket before sending any response (simulates stale keep-alive EOF)
                    self.connection.close()
                    return
                if self.path == "/redir":
                    self.send_response(302)
                    self.send_header("Location", "/api/frame/state?scr=1080x1920")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/missing":
                    self.send_response(404)
                    self.send_header("Content-Length", "9")
                    self.end_headers()
                    self.wfile.write(b"not found")
                    return
                if self.path.startswith("/media/"):
                    body = b"JPEG-BYTES" * 100
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                ae = (self.headers.get("Accept-Encoding") or "").lower()
                use_gz = "gzip" in ae
                body = gz_payload if use_gz else payload
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if use_gz:
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                self.server.counter.mark_done()

        srv, base = start_server(PollHandler)
        try:
            url = base + "/api/frame/state?scr=1080x1920"
            n_polls = 20

            # --- Baseline: urllib.request.urlopen per poll (no gzip, new TCP conn each poll) ---
            srv.counter.reset()
            for _ in range(n_polls):
                with urllib.request.urlopen(url, timeout=5) as r:
                    data = r.read()
                self.assertEqual(data, payload)
            srv.counter.wait_done(n_polls)
            base_sent = srv.counter.client_sent
            base_recv = srv.counter.client_recv
            base_conns = srv.counter.tcp_conns
            self.assertEqual(base_conns, n_polls)

            # --- Test both player-layers.py and player.py ---
            for label, mod in (("player-layers", pl_mod), ("player.py", pc_mod)):
                srv.counter.reset()
                seen_headers.clear()
                p = object.__new__(mod.Player)
                for _ in range(n_polls):
                    got = p.get(url, timeout=5)
                    self.assertEqual(got, payload)
                srv.counter.wait_done(n_polls)
                opt_sent = srv.counter.client_sent
                opt_recv = srv.counter.client_recv
                opt_conns = srv.counter.tcp_conns

                self.assertEqual(opt_conns, 1, f"{label}: 20 polls must reuse 1 Keep-Alive TCP connection")
                self.assertTrue(
                    all("gzip" in hdrs.get("Accept-Encoding", "").lower() for _, hdrs in seen_headers),
                    f"{label}: /api/frame/state must send Accept-Encoding: gzip",
                )
                record_bench(
                    f"{label}: {n_polls}x /api/frame/state polls",
                    base_sent, base_recv, opt_sent, opt_recv,
                    extra=f"TCP conns {base_conns}->{opt_conns}",
                )

                # Media URL must NOT send Accept-Encoding: gzip
                seen_headers.clear()
                mdata = p.get(base + "/media/pic.jpg", timeout=5)
                self.assertEqual(mdata, b"JPEG-BYTES" * 100)
                self.assertNotIn("Accept-Encoding", seen_headers[-1][1])

                # 302 redirect followed cleanly
                rdata = p.get(base + "/redir", timeout=5)
                self.assertEqual(rdata, payload)

                # 404 raises urllib.error.HTTPError
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    p.get(base + "/missing", timeout=5)
                self.assertEqual(ctx.exception.code, 404)

                # Stale keep-alive socket drop recovers transparently with 1x reconnect
                force_close_once[0] = True
                recovered = p.get(base + "/drop-once", timeout=5)
                self.assertEqual(recovered, payload)

                p._close_http()
        finally:
            srv.shutdown()
            srv.server_close()


class ClassicPlayerScreenOffAndPosterTests(unittest.TestCase):
    def test_screen_off_pauses_polling_and_video_failure_reuses_poster(self):
        # 1. screen_off() checks /run/eo1-dimmed
        real_exists = pc_mod.os.path.exists
        with mock.patch.object(pc_mod.os.path, "exists", side_effect=lambda p: True if p == "/run/eo1-dimmed" else real_exists(p)):
            self.assertTrue(pc_mod.screen_off())

        # 2. run() pauses /api/frame/state polls when screen_off() is True, resumes when False
        p = object.__new__(pc_mod.Player)
        p.base = "http://127.0.0.1:9"
        p.key = None
        p.paused = None
        p.last_status = {}
        p.wake = threading.Event()
        p.black = Image.new("RGB", (16, 16))
        p.poster = "/poster/v1.jpg"
        p.video_poster = Image.new("RGB", (16, 16), (10, 20, 30))
        p.pre = {}
        p.pre_lock = threading.Lock()
        p.status = lambda **kw: None
        p.apply = lambda st: None
        p.prefetch = lambda nxt: None

        shown = []

        class FakePanel:
            def to_panel(self, im):
                return im

            def show(self, im, fade):
                shown.append((im, fade))

        class FakeVideo:
            def __init__(self):
                self.failed = True
                self.playing = False
                self.stopped = 0

            def stop(self):
                self.stopped += 1

        p.panel = FakePanel()
        p.video = FakeVideo()
        polls = []
        fetches = []

        def fake_get(url, timeout=8):
            polls.append(url)
            return b'{"poll_ms": 5000}'

        p.get = fake_get
        p.fetch = lambda u: (fetches.append(u), b"")[1]

        # Simulate 5 loop ticks: first 3 ticks screen_off=True (no polls!), ticks 4-5 screen_off=False (polls + video failure!)
        screen_seq = iter([True, True, True, False, False])
        waits = []

        class StopLoop(Exception):
            pass

        def fake_wait(delay):
            waits.append(delay)
            if len(waits) >= 5:
                raise StopLoop()
            return False

        p.wake.wait = fake_wait
        with mock.patch.object(pc_mod, "screen_off", side_effect=lambda: next(screen_seq)), \
             mock.patch.object(pc_mod, "notify"), \
             mock.patch.object(pc_mod, "LAST", "/nonexistent-last-jpg"):
            with self.assertRaises(StopLoop):
                p.run()

        self.assertEqual(len(polls), 2, "Must NOT poll while screen_off() is True (3 off ticks, 2 on ticks)")
        self.assertEqual(waits[:3], [30, 30, 30], "Screen-off ticks should sleep 30s")
        self.assertEqual(len(fetches), 0, "video.failed must reuse self.video_poster without re-fetching self.poster")
        self.assertIn((p.video_poster, 0), shown, "video.failed must display cached self.video_poster")


class UpdateGzipAndEtagCacheTests(unittest.TestCase):
    def test_eo1_update_gzip_and_304_etag_caching(self):
        rel_v1 = {
            "tag_name": "v2.1.0",
            "name": "EO1bian v2.1.0",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-12-01T12:00:00Z",
            "body": "## Release Notes v2.1.0\n" + ("- Improved display performance and wire efficiency.\n" * 80),
            "author": {"login": "winner00", "html_url": "https://github.com/winner00"},
            "assets": [
                {
                    "name": "eo1bian-update.tar",
                    "size": 14_500_000,
                    "browser_download_url": "https://example.invalid/v2.1.0/eo1bian-update.tar",
                    "content_type": "application/x-tar",
                },
                {
                    "name": "SHA256SUMS",
                    "size": 512,
                    "browser_download_url": "https://example.invalid/v2.1.0/SHA256SUMS",
                },
            ],
            "extra_metadata": {"changelog": ["entry %d" % i for i in range(150)]},
        }
        rel_v2 = dict(rel_v1, tag_name="v2.2.0", body="## v2.2.0\nNew release!")
        state = {"rel": rel_v1, "etag": 'W/"rel-v2.1.0"'}
        seen_inm = []

        class GitHubHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.server.counter.add_req()
                inm = self.headers.get("If-None-Match")
                seen_inm.append((self.path, inm, self.headers.get("Accept-Encoding")))
                if inm and inm == state["etag"]:
                    self.send_response(304)
                    self.send_header("ETag", state["etag"])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    self.wfile.flush()
                    self.server.counter.mark_done()
                    return
                raw = json.dumps(state["rel"]).encode("utf-8")
                ae = (self.headers.get("Accept-Encoding") or "").lower()
                use_gz = "gzip" in ae
                body = gzip.compress(raw) if use_gz else raw
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("ETag", state["etag"])
                if use_gz:
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                self.server.counter.mark_done()

        srv, base = start_server(GitHubHandler)
        try:
            url = base + "/repos/winner00/eo1bian/releases/latest"

            # --- Baseline: 5 checks (or check + apply + repeat checks) with no gzip, no ETag ---
            srv.counter.reset()
            for _ in range(5):
                req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "eo1bian"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    _ = json.load(r)
            srv.counter.wait_done(5)
            base5_sent, base5_recv = srv.counter.client_sent, srv.counter.client_recv

            # Single repeat check baseline (2nd call)
            srv.counter.reset()
            req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "eo1bian"})
            with urllib.request.urlopen(req, timeout=10) as r:
                _ = json.load(r)
            srv.counter.wait_done(1)
            base1_sent, base1_recv = srv.counter.client_sent, srv.counter.client_recv

            # --- Optimized: eo1-update with gzip + ETag / 304 cache ---
            with tempfile.TemporaryDirectory() as d:
                cache_file = os.path.join(d, "eo1-update-cache.json")
                with mock.patch.object(upd_mod, "CACHE_PATH", cache_file), \
                     mock.patch.object(upd_mod, "channel", return_value=url), \
                     mock.patch.object(upd_mod, "current", return_value="v2.0.0"):

                    srv.counter.reset()
                    seen_inm.clear()

                    # Call 1: cold cache -> gzipped 200 OK
                    st1 = upd_mod.check()
                    srv.counter.wait_done(1)
                    self.assertTrue(st1["available"])
                    self.assertEqual(st1["latest"], "v2.1.0")
                    self.assertIsNone(seen_inm[0][1])
                    self.assertIn("gzip", (seen_inm[0][2] or "").lower())
                    self.assertTrue(os.path.exists(cache_file))
                    c1_sent, c1_recv = srv.counter.client_sent, srv.counter.client_recv

                    # Call 2: warm cache (e.g., apply() right after check()) -> 304 Not Modified
                    srv.counter.reset()
                    st2, asset2 = upd_mod._check()
                    srv.counter.wait_done(1)
                    self.assertEqual(st2["latest"], "v2.1.0")
                    self.assertEqual(asset2["name"], "eo1bian-update.tar")
                    self.assertEqual(seen_inm[-1][1], 'W/"rel-v2.1.0"')
                    c2_sent, c2_recv = srv.counter.client_sent, srv.counter.client_recv

                    # Calls 3..5: total 5 checks comparison
                    for _ in range(3):
                        st_n = upd_mod.check()
                        self.assertEqual(st_n["latest"], "v2.1.0")
                    srv.counter.wait_done(4)
                    opt5_sent = c1_sent + srv.counter.client_sent
                    opt5_recv = c1_recv + srv.counter.client_recv

                    record_bench(
                        "eo1-update: repeat check / check->apply (304)",
                        base1_sent, base1_recv, c2_sent, c2_recv,
                        extra="200->304",
                    )
                    record_bench(
                        "eo1-update: 5 checks (1x gzip 200 + 4x 304)",
                        base5_sent, base5_recv, opt5_sent, opt5_recv,
                        extra="ETag cached",
                    )
                    self.assertGreater((1.0 - (c2_sent + c2_recv) / (base1_sent + base1_recv)) * 100.0, 90.0)

                    # New release published -> ETag changes -> 200 OK updates cache
                    state["rel"] = rel_v2
                    state["etag"] = 'W/"rel-v2.2.0"'
                    st_new = upd_mod.check()
                    self.assertEqual(st_new["latest"], "v2.2.0")
                    with open(cache_file, encoding="utf-8") as f:
                        saved = json.load(f)
                    self.assertEqual(saved["etag"], 'W/"rel-v2.2.0"')
                    self.assertEqual(saved["tag"], "v2.2.0")

                    # Different URL/channel must NOT send stale If-None-Match
                    url2 = base + "/repos/other/repo/releases/latest"
                    with mock.patch.object(upd_mod, "channel", return_value=url2):
                        upd_mod.check()
                    self.assertIsNone(seen_inm[-1][1], "Different update URL must not reuse previous ETag")
        finally:
            srv.shutdown()
            srv.server_close()


class NetwatchProbeTests(unittest.TestCase):
    def test_netwatch_syntax_and_head_probe_wire_bytes(self):
        script_path = os.path.join(BIN, "eo1-netwatch")
        r = subprocess.run(["sh", "-n", script_path], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"sh -n failed: {r.stderr}")

        with open(script_path, encoding="utf-8") as f:
            src = f.read()
        self.assertIn('curl -sI --connect-timeout 2 -m 2 -o /dev/null "http://$gw:$p/"', src)
        self.assertIn('curl -s --compressed -m 5 -o /dev/null "$ORIGIN/healthz"', src)

        if not shutil.which("curl"):
            return

        # Simulate a 32 KB router admin HTML page served on port 80
        router_html = ("<!doctype html><html><head><title>Router Admin</title></head><body>"
                       + ("<div class='row'>Status OK - Gateway Firmware 4.2</div>\n" * 600)
                       + "</body></html>").encode("utf-8")

        class RouterHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.server.counter.add_req()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(router_html)))
                self.end_headers()
                self.wfile.write(router_html)
                self.wfile.flush()
                self.server.counter.mark_done()

            def do_HEAD(self):
                self.server.counter.add_req()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(router_html)))
                self.end_headers()
                self.wfile.flush()
                self.server.counter.mark_done()

        srv, base = start_server(RouterHandler)
        try:
            # Baseline: curl -s (GET)
            srv.counter.reset()
            r_get = subprocess.run(
                ["curl", "-s", "--connect-timeout", "2", "-m", "2", "-o", "/dev/null", base + "/"],
                capture_output=True,
            )
            self.assertEqual(r_get.returncode, 0)
            srv.counter.wait_done(1)
            base_sent, base_recv = srv.counter.client_sent, srv.counter.client_recv

            # Optimized: curl -sI (HEAD)
            srv.counter.reset()
            r_head = subprocess.run(
                ["curl", "-sI", "--connect-timeout", "2", "-m", "2", "-o", "/dev/null", base + "/"],
                capture_output=True,
            )
            self.assertEqual(r_head.returncode, 0)
            srv.counter.wait_done(1)
            opt_sent, opt_recv = srv.counter.client_sent, srv.counter.client_recv

            record_bench(
                "eo1-netwatch: gateway probe (32KB router page)",
                base_sent, base_recv, opt_sent, opt_recv,
                extra="GET->HEAD",
            )
            self.assertGreater((1.0 - (opt_sent + opt_recv) / (base_sent + base_recv)) * 100.0, 98.0)
        finally:
            srv.shutdown()
            srv.server_close()


def print_benchmark_summary():
    if not BENCHMARKS:
        return
    print("\n=== Measured Raw Wire Bytes (Loopback TCP Sockets) ===")
    hdr = f"{'Scenario':<46} | {'Base S/R (Tot)':>22} | {'Opt S/R (Tot)':>22} | {'Saved':>7} | Notes"
    print(hdr)
    print("-" * len(hdr))
    for name, bs, br, bt, os_, or_, ot, pct, extra in BENCHMARKS:
        bstr = f"{bs}/{br} ({bt})"
        ostr = f"{os_}/{or_} ({ot})"
        print(f"{name:<46} | {bstr:>22} | {ostr:>22} | {pct:6.2f}% | {extra}")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromModule(__import__(__name__))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    print_benchmark_summary()
    raise SystemExit(0 if result.wasSuccessful() else 1)
