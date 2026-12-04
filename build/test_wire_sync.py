#!/usr/bin/env python3
"""Wire-byte tests & benchmarks for EO1bian gallery-sync.py and gallery-template/build.py.

Measures real raw wire bytes (HTTP request lines + headers + bodies sent & received over real
loopback TCP sockets) comparing baseline vs optimized behavior, plus functional correctness,
edge cases, and backwards compatibility.

Run: python3 build/test_wire_sync.py
"""
import gzip
import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EO1_LIB = os.path.join(REPO, "overlay", "usr", "local", "lib", "eo1")


def load_mod(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


gs = load_mod("eo1_gallery_sync_wire", os.path.join(EO1_LIB, "gallery-sync.py"))
gb = load_mod("eo1_gallery_build_wire", os.path.join(REPO, "gallery-template", "build.py"))

BENCH_RESULTS = []


class _CountingSocket:
    """Wraps a real TCP socket to count every raw wire byte sent & received."""

    def __init__(self, sock, counter):
        self._sock = sock
        self._counter = counter

    def recv(self, bufsize, flags=0):
        data = self._sock.recv(bufsize, flags)
        self._counter.add_rx(len(data))
        return data

    def recv_into(self, buffer, nbytes=0, flags=0):
        n = self._sock.recv_into(buffer, nbytes, flags)
        self._counter.add_rx(n)
        return n

    def send(self, data, flags=0):
        n = self._sock.send(data, flags)
        self._counter.add_tx(n)
        return n

    def sendall(self, data, flags=0):
        self._sock.sendall(data, flags)
        self._counter.add_tx(len(data))

    def makefile(self, mode="r", buffering=None, *args, **kwargs):
        # Wrap through _CountingRawIO so rfile/wfile go through recv_into / send
        raw = _CountingRawIO(self._sock, self._counter)
        if "b" in mode:
            if buffering == 0:
                return raw
            bufsz = io.DEFAULT_BUFFER_SIZE if (buffering is None or buffering < 0) else buffering
            if "w" in mode:
                return io.BufferedWriter(raw, bufsz)
            return io.BufferedReader(raw, bufsz)
        return self._sock.makefile(mode, buffering, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._sock, name)


class _CountingRawIO(io.RawIOBase):
    def __init__(self, sock, counter):
        self._sock = sock
        self._counter = counter

    def readable(self):
        return True

    def writable(self):
        return True

    def readinto(self, b):
        n = self._sock.recv_into(b)
        self._counter.add_rx(n)
        return n

    def write(self, b):
        n = self._sock.send(b)
        self._counter.add_tx(n)
        return n


class WireCounter:
    """Tracks raw wire bytes from the client's perspective:
    sent = client -> server (server rx), recv = server -> client (server tx)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        with self._lock:
            self.client_sent = 0
            self.client_recv = 0
            self.connections = 0
            self.requests = 0

    def add_rx(self, n):
        with self._lock:
            self.client_sent += n

    def add_tx(self, n):
        with self._lock:
            self.client_recv += n

    def add_conn(self):
        with self._lock:
            self.connections += 1

    def add_req(self):
        with self._lock:
            self.requests += 1

    @property
    def total(self):
        return self.client_sent + self.client_recv


class WireCountingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, addr, handler_cls):
        self.wire = WireCounter()
        super().__init__(addr, handler_cls)

    def get_request(self):
        sock, addr = super().get_request()
        self.wire.add_conn()
        return _CountingSocket(sock, self.wire), addr


def _start_server(handler_cls):
    srv = WireCountingHTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, srv.server_address[1]


def _make_photo_bytes(w, h, seed=42, fmt="JPEG", quality=95):
    """Generate a realistic non-trivial image (gradients + fine texture) so JPEG sizes reflect real photos."""
    rng = random.Random(seed)
    # Build a 1/4-scale noisy gradient and upscale + add high-frequency texture fast in pure Python/Pillow
    bw, bh = max(8, w // 4), max(8, h // 4)
    buf = bytearray(bw * bh * 3)
    idx = 0
    for y in range(bh):
        gy = int(255 * y / max(1, bh - 1))
        for x in range(bw):
            gx = int(255 * x / max(1, bw - 1))
            n = rng.randint(-35, 35)
            buf[idx] = max(0, min(255, gx + n))
            buf[idx + 1] = max(0, min(255, gy + n))
            buf[idx + 2] = max(0, min(255, ((gx + gy) // 2) - n))
            idx += 3
    im = Image.frombytes("RGB", (bw, bh), bytes(buf)).resize((w, h), Image.BICUBIC)
    out = io.BytesIO()
    if fmt == "PNG":
        im.save(out, "PNG")
    else:
        im.save(out, "JPEG", quality=quality)
    return out.getvalue()


def _sample_github_manifest(n_items=120):
    items = []
    for i in range(n_items):
        key = hashlib.sha1(f"images/Album{i % 4}/photo_{i:04d}.jpg".encode()).hexdigest()[:16]
        sha = hashlib.sha256(f"file-{i}".encode()).hexdigest()
        items.append({
            "id": key,
            "source": f"images/Album{i % 4}/photo_{i:04d}.jpg",
            "src_sha256": sha,
            "type": "image",
            "album": f"Album{i % 4}",
            "title": f"Gallery Artwork Number {i:04d}",
            "duration": 60,
            "file": f"img/{key}.jpg",
            "file_sha256": sha,
            "file_size": 240000 + i * 100,
        })
    return {
        "version": 1,
        "built": 1733000000,
        "settings": {"shuffle": True, "transition": 3.0, "image_duration": 60, "albums": []},
        "items": items,
        "failed": [],
    }


def _sample_immich_assets(album_id, n_images=120, n_videos=15, n_trashed=5, shared_ids=()):
    assets = []
    for aid in shared_ids:
        assets.append({
            "id": aid,
            "type": "IMAGE",
            "isTrashed": False,
            "checksum": hashlib.sha1((aid + "-chk").encode()).hexdigest(),
            "thumbhash": "1QcSHQRnh493V4dIh4eXh1h4kJUI",
            "fileCreatedAt": "2024-01-01T00:00:00.000Z",
            "localDateTime": "2024-01-01T00:00:00.000Z",
            "exifInfo": {
                "make": "Fujifilm", "model": "X-T5", "lensModel": "XF35mmF1.4 R",
                "fNumber": 2.0, "iso": 160, "focalLength": 35, "city": "Kyoto",
                "description": f"Shared artwork {aid}",
            },
        })
    for i in range(n_images):
        aid = f"{album_id}-img-{i:04d}"
        assets.append({
            "id": aid,
            "type": "IMAGE",
            "isTrashed": False,
            "checksum": hashlib.sha1((aid + "-chk").encode()).hexdigest(),
            "thumbhash": "1QcSHQRnh493V4dIh4eXh1h4kJUI",
            "fileCreatedAt": f"2024-05-{(i % 28) + 1:02d}T12:{i % 60:02d}:00.000Z",
            "localDateTime": f"2024-05-{(i % 28) + 1:02d}T12:{i % 60:02d}:00.000Z",
            "exifInfo": {
                "make": "Sony", "model": "ILCE-7M4", "lensModel": "FE 24-70mm F2.8 GM II",
                "fNumber": 2.8, "iso": 400, "focalLength": 50, "city": "San Francisco",
                "description": f"Immich Photo {album_id} #{i:04d}",
            },
        })
    for i in range(n_videos):
        aid = f"{album_id}-vid-{i:04d}"
        assets.append({
            "id": aid,
            "type": "VIDEO",
            "isTrashed": False,
            "checksum": hashlib.sha1((aid + "-v").encode()).hexdigest(),
            "thumbhash": "2QcSHQRnh493V4dIh4eXh1h4kJUI",
            "fileCreatedAt": f"2024-06-{(i % 28) + 1:02d}T10:00:00.000Z",
            "exifInfo": {"description": f"Large video clip {i}" * 4, "make": "Apple", "model": "iPhone 15 Pro"},
        })
    for i in range(n_trashed):
        aid = f"{album_id}-trash-{i:04d}"
        assets.append({
            "id": aid,
            "type": "IMAGE",
            "isTrashed": True,
            "checksum": hashlib.sha1((aid + "-t").encode()).hexdigest(),
            "thumbhash": "3QcSHQRnh493V4dIh4eXh1h4kJUI",
            "fileCreatedAt": "2024-07-01T10:00:00.000Z",
            "exifInfo": {"description": f"Trashed photo {i}" * 4},
        })
    return assets


class WireSyncTests(unittest.TestCase):
    def setUp(self):
        gs._close_http_pool()

    def tearDown(self):
        gs._close_http_pool()

    def test_01_github_gzip_etag_304_and_benchmark(self):
        manifest_obj = _sample_github_manifest(120)
        state = {
            "raw": json.dumps(manifest_obj, indent=1).encode(),
            "etag": '"gh-etag-v1"',
            "seen_headers": [],
            "binary_headers": [],
        }
        img_blob = b"\xff\xd8\xff\xe0" + b"J" * 2048

        class GitHubHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.server.wire.add_req()
                if "manifest.json" in self.path:
                    state["seen_headers"].append(dict(self.headers.items()))
                    inm = self.headers.get("If-None-Match")
                    if inm == state["etag"]:
                        self.send_response(304)
                        self.send_header("ETag", state["etag"])
                        self.end_headers()
                        return
                    body = state["raw"]
                    ae = (self.headers.get("Accept-Encoding") or "").lower()
                    use_gz = "gzip" in ae
                    if use_gz:
                        body = gzip.compress(body)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("ETag", state["etag"])
                    if use_gz:
                        self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    state["binary_headers"].append(dict(self.headers.items()))
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(img_blob)))
                    self.end_headers()
                    self.wfile.write(img_blob)

        srv, port = _start_server(GitHubHandler)
        try:
            with tempfile.TemporaryDirectory() as d:
                tok = os.path.join(d, "token")
                etag_file = os.path.join(d, "etag.json")
                with open(tok, "w") as f:
                    f.write("ghp_testtoken123")
                cfg = {"github_repo": "owner/gallery", "github_branch": "eo1"}

                # Baseline simulation: 60 polls with fresh urllib.request.urlopen (no gzip, no ETag, no keep-alive)
                srv.wire.reset()
                base_url = f"http://127.0.0.1:{port}/repos/owner/gallery/contents/manifest.json?ref=eo1"
                base_hdrs = {
                    "Authorization": "Bearer ghp_testtoken123",
                    "Accept": "application/vnd.github.raw",
                    "User-Agent": "eo1-gallery-sync",
                    "X-GitHub-Api-Version": "2022-11-28",
                }
                for _ in range(60):
                    with urllib.request.urlopen(urllib.request.Request(base_url, headers=base_hdrs), timeout=10) as r:
                        _ = json.loads(r.read())
                base_sent, base_recv, base_conns = srv.wire.client_sent, srv.wire.client_recv, srv.wire.connections

                # Optimized: 60 polls via gs.from_github (gzip + ETag/304 + Keep-Alive)
                srv.wire.reset()
                state["seen_headers"].clear()
                gs._close_http_pool()
                with mock.patch.object(gs, "GITHUB_API", f"http://127.0.0.1:{port}"), \
                     mock.patch.object(gs, "TOKEN", tok), \
                     mock.patch.object(gs, "ETAG_CACHE", etag_file):
                    m1, files1, hdrs1 = gs.from_github(cfg)
                    self.assertEqual(len(m1["items"]), 120)
                    self.assertEqual(len(files1), 120)
                    # Returned binary headers must NOT carry Accept-Encoding or If-None-Match
                    self.assertNotIn("Accept-Encoding", hdrs1)
                    self.assertNotIn("If-None-Match", hdrs1)
                    for _ in range(59):
                        m2, files2, _ = gs.from_github(cfg)
                        self.assertIsNone(m2)
                        self.assertIsNone(files2)
                    opt_sent, opt_recv, opt_conns = srv.wire.client_sent, srv.wire.client_recv, srv.wire.connections

                    # Verify binary fetch does NOT send gzip or If-None-Match and reuses keep-alive
                    dst_img = os.path.join(d, "one.jpg")
                    first_url = next(iter(files1.values()))[0]
                    gs.fetch(first_url, dst_img, hdrs1)
                    self.assertEqual(open(dst_img, "rb").read(), img_blob)
                    self.assertNotIn("gzip", (state["binary_headers"][0].get("Accept-Encoding") or "").lower())
                    self.assertIsNone(state["binary_headers"][0].get("If-None-Match"))

                    # Verify ETag change triggers full 200 refresh
                    manifest_obj["built"] = 1733000999
                    state["raw"] = json.dumps(manifest_obj, separators=(",", ":")).encode()
                    state["etag"] = '"gh-etag-v2"'
                    m3, files3, _ = gs.from_github(cfg)
                    self.assertIsNotNone(m3)
                    self.assertEqual(m3["built"], 1733000999)
                    self.assertEqual(len(files3), 120)

                # Assertions on protocol & savings
                self.assertIn("gzip", state["seen_headers"][0].get("Accept-Encoding", "").lower())
                self.assertEqual(state["seen_headers"][1].get("If-None-Match"), '"gh-etag-v1"')
                self.assertEqual(opt_conns, 1, f"expected 1 keep-alive TCP conn, got {opt_conns}")
                self.assertEqual(base_conns, 60)
                self.assertLess(opt_sent + opt_recv, (base_sent + base_recv) * 0.05)

                BENCH_RESULTS.append((
                    "GitHub API 60 idle polls (120 items)",
                    base_sent, base_recv, opt_sent, opt_recv,
                    f"conns {base_conns}->{opt_conns}",
                ))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_02_immich_cache_filter_gzip_headers_and_benchmark(self):
        a1_assets = _sample_immich_assets("alb1", n_images=100, n_videos=15, n_trashed=5, shared_ids=("shared-001",))
        a2_assets = _sample_immich_assets("alb2", n_images=50, n_videos=10, n_trashed=3, shared_ids=("shared-001",))
        photo_raw = _make_photo_bytes(3000, 2000, seed=7)
        preview_raw = _make_photo_bytes(1440, 960, seed=7)

        state = {
            "albums": {
                "alb1": {
                    "id": "alb1", "albumName": "Travel", "assetCount": 121,
                    "updatedAt": "2025-01-10T10:00:00.000Z",
                    "lastModifiedAssetTimestamp": "2025-01-10T09:59:00.000Z",
                    "assets": a1_assets,
                },
                "alb2": {
                    "id": "alb2", "albumName": "Family", "assetCount": 64,
                    "updatedAt": "2025-01-10T11:00:00.000Z",
                    "lastModifiedAssetTimestamp": "2025-01-10T10:59:00.000Z",
                    "assets": a2_assets,
                },
            },
            "search_calls": 0,
            "search_bodies": [],
            "thumb_reqs": [],
            "fail_search_404": False,
        }

        class ImmichHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send_json(self, obj, code=200):
                raw = json.dumps(obj).encode()
                ae = (self.headers.get("Accept-Encoding") or "").lower()
                use_gz = "gzip" in ae
                if use_gz:
                    raw = gzip.compress(raw)
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                if use_gz:
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self.server.wire.add_req()
                if self.headers.get("x-api-key") != "immich-secret-key":
                    self._send_json({"error": "unauthorized"}, 401)
                    return
                if self.path.startswith("/api/albums/"):
                    rest = self.path[len("/api/albums/"):]
                    alb_id, _, qs = rest.partition("?")
                    alb = state["albums"].get(alb_id)
                    if not alb:
                        self._send_json({"error": "not found"}, 404)
                        return
                    if "withoutAssets=true" in qs:
                        meta = {k: v for k, v in alb.items() if k != "assets"}
                        self._send_json(meta)
                    else:
                        self._send_json(alb)
                    return
                if self.path.startswith("/api/assets/") and "/thumbnail" in self.path:
                    state["thumb_reqs"].append((self.path, dict(self.headers.items())))
                    body = preview_raw if "size=preview" in self.path else photo_raw
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self._send_json({"error": "not found"}, 404)

            def do_POST(self):
                self.server.wire.add_req()
                if self.headers.get("x-api-key") != "immich-secret-key":
                    self._send_json({"error": "unauthorized"}, 401)
                    return
                ln = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(ln))
                state["search_calls"] += 1
                state["search_bodies"].append(body)
                if state["fail_search_404"]:
                    self._send_json({"error": "not found"}, 404)
                    return
                alb_id = body["albumIds"][0]
                items = list(state["albums"][alb_id]["assets"])
                if body.get("type"):
                    items = [a for a in items if a.get("type") == body["type"]]
                if body.get("isTrashed") is False:
                    items = [a for a in items if not a.get("isTrashed")]
                self._send_json({"assets": {"items": items, "nextPage": None}})

        srv, port = _start_server(ImmichHandler)
        try:
            with tempfile.TemporaryDirectory() as d:
                key_file = os.path.join(d, "immich-key")
                cache_file = os.path.join(d, "immich-cache.json")
                with open(key_file, "w") as f:
                    f.write("immich-secret-key")
                base = f"http://127.0.0.1:{port}"
                cfg = {"immich_url": base, "immich_albums": "alb1,alb2"}

                # Baseline simulation: 60 idle polls + 1 change poll (no gzip, no type/isTrashed filter, no cache, no keep-alive)
                srv.wire.reset()
                base_hdrs = {"x-api-key": "immich-secret-key", "Accept": "application/json", "User-Agent": "eo1-gallery-sync"}
                for poll in range(61):
                    for alb_id in ("alb1", "alb2"):
                        with urllib.request.urlopen(
                            urllib.request.Request(f"{base}/api/albums/{alb_id}?withoutAssets=true", headers=base_hdrs),
                            timeout=10,
                        ) as r:
                            _ = json.loads(r.read())
                        body = json.dumps({"albumIds": [alb_id], "page": 1, "size": 500, "withExif": True}).encode()
                        with urllib.request.urlopen(
                            urllib.request.Request(
                                f"{base}/api/search/metadata",
                                headers=dict(base_hdrs, **{"Content-Type": "application/json"}),
                                data=body,
                            ),
                            timeout=10,
                        ) as r:
                            _ = json.loads(r.read())
                base_sent, base_recv, base_conns = srv.wire.client_sent, srv.wire.client_recv, srv.wire.connections

                # Optimized: 60 idle polls + 1 change poll
                srv.wire.reset()
                state["search_calls"] = 0
                state["search_bodies"].clear()
                gs._close_http_pool()
                with mock.patch.object(gs, "IMMICH_KEY", key_file), \
                     mock.patch.object(gs, "IMMICH_CACHE", cache_file):
                    m0, f0, h0 = gs.from_immich(cfg)
                    # 100 + 50 + 1 shared (deduped once!) = 151 images
                    self.assertEqual(len(m0["items"]), 151)
                    self.assertEqual(len(f0), 151)
                    self.assertEqual(state["search_calls"], 2)
                    # Verify type=IMAGE and isTrashed=False sent in search body
                    for b in state["search_bodies"]:
                        self.assertEqual(b.get("type"), "IMAGE")
                        self.assertIs(b.get("isTrashed"), False)
                    # Verify returned img headers use image/*, NOT application/json
                    self.assertTrue(h0["Accept"].startswith("image/"))
                    self.assertNotIn("application/json", h0["Accept"])

                    # 59 idle polls -> 0 additional search calls!
                    for _ in range(59):
                        mi, fi, _ = gs.from_immich(cfg)
                        self.assertEqual(len(mi["items"]), 151)
                        self.assertEqual(len(fi), 151)
                    self.assertEqual(state["search_calls"], 2)

                    # 1 change poll: bump alb1 updatedAt + add 1 photo -> only alb1 re-queries!
                    state["albums"]["alb1"]["updatedAt"] = "2025-01-10T12:00:00.000Z"
                    state["albums"]["alb1"]["assetCount"] = 122
                    state["albums"]["alb1"]["assets"].append({
                        "id": "alb1-new-9999", "type": "IMAGE", "isTrashed": False,
                        "checksum": "newchk", "thumbhash": "newth",
                        "fileCreatedAt": "2025-01-10T12:00:00.000Z",
                        "exifInfo": {"description": "Brand New"},
                    })
                    m_chg, f_chg, _ = gs.from_immich(cfg)
                    self.assertEqual(len(m_chg["items"]), 152)
                    self.assertEqual(len(f_chg), 152)
                    self.assertEqual(state["search_calls"], 3)
                    opt_sent, opt_recv, opt_conns = srv.wire.client_sent, srv.wire.client_recv, srv.wire.connections

                    # TTL expiry (> 20 min) refreshes even without signature change
                    real_time = time.time()
                    with mock.patch.object(gs.time, "time", return_value=real_time + gs.IMMICH_CACHE_TTL + 5):
                        m_ttl, _, _ = gs.from_immich(cfg)
                        self.assertEqual(len(m_ttl["items"]), 152)
                        self.assertEqual(state["search_calls"], 5)

                    # Fallback to GET /api/albums/<album> on 404 from /api/search/metadata
                    os.remove(cache_file)
                    state["fail_search_404"] = True
                    m_fb, f_fb, _ = gs.from_immich(cfg)
                    self.assertEqual(len(m_fb["items"]), 152)
                    self.assertEqual(len(f_fb), 152)
                    state["fail_search_404"] = False

                    # Binary image fetch headers & immich_size=preview vs default fullsize
                    state["thumb_reqs"].clear()
                    dst_full = os.path.join(d, "full.jpg")
                    first_u = next(iter(f0.values()))[0]
                    gs.fetch(first_u, dst_full, h0, fit=True)
                    im_full = Image.open(dst_full)
                    self.assertTrue(max(im_full.size) <= 2560 and min(im_full.size) <= 1920)
                    self.assertIn("size=fullsize", state["thumb_reqs"][-1][0])
                    self.assertTrue(state["thumb_reqs"][-1][1].get("Accept", "").startswith("image/"))
                    self.assertNotIn("gzip", state["thumb_reqs"][-1][1].get("Accept-Encoding", "").lower())

                    # Verify fit_picture preserves full Q92/4:4:4 artwork quality
                    self.assertEqual(im_full.format, "JPEG")
                    self.assertGreater(os.path.getsize(dst_full), 100_000)

                    # Opt-in immich_size=preview
                    _, f_prev, h_prev = gs.from_immich(dict(cfg, immich_size="preview"))
                    dst_prev = os.path.join(d, "prev.jpg")
                    gs.fetch(next(iter(f_prev.values()))[0], dst_prev, h_prev, fit=True)
                    self.assertIn("size=preview", state["thumb_reqs"][-1][0])

                self.assertEqual(opt_conns, 1)
                self.assertLess(opt_sent + opt_recv, (base_sent + base_recv) * 0.05)

                BENCH_RESULTS.append((
                    "Immich 60 idle + 1 change poll (2 albums, 151 imgs)",
                    base_sent, base_recv, opt_sent, opt_recv,
                    f"conns {base_conns}->{opt_conns}",
                ))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_03_lan_server_headers_gzip_304_and_benchmark(self):
        playlist = {
            "source": {"name": "Living Room", "shuffle": True},
            "transition": 3,
            "items": [
                {"id": i, "type": "image", "title": f"LAN Photo {i:03d}", "duration": 60,
                 "url": f"/media/photo_{i:03d}.jpg", "size": 300000}
                for i in range(100)
            ],
        }
        state = {
            "raw": json.dumps(playlist).encode(),
            "etag": '"lan-pl-v1"',
            "headers": [],
        }

        class ServerHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.server.wire.add_req()
                state["headers"].append(dict(self.headers.items()))
                if self.headers.get("If-None-Match") == state["etag"]:
                    self.send_response(304)
                    self.send_header("ETag", state["etag"])
                    self.end_headers()
                    return
                body = state["raw"]
                use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                if use_gz:
                    body = gzip.compress(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("ETag", state["etag"])
                if use_gz:
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, port = _start_server(ServerHandler)
        try:
            with tempfile.TemporaryDirectory() as d:
                etag_file = os.path.join(d, "etag.json")
                cfg = {"server": f"http://127.0.0.1:{port}/frame"}

                # Baseline: 60 polls with raw urlopen(url) (buggy: no headers, no gzip, no ETag, no keep-alive)
                srv.wire.reset()
                for _ in range(60):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/frame/playlist?scr=1080x1920", timeout=10) as r:
                        _ = json.loads(r.read())
                base_sent, base_recv, base_conns = srv.wire.client_sent, srv.wire.client_recv, srv.wire.connections

                # Optimized: 60 polls via gs.from_server
                srv.wire.reset()
                state["headers"].clear()
                gs._close_http_pool()
                with mock.patch.object(gs, "ETAG_CACHE", etag_file):
                    m1, f1, h1 = gs.from_server(cfg)
                    self.assertEqual(len(m1["items"]), 100)
                    self.assertEqual(len(f1), 100)
                    self.assertEqual(h1, {"User-Agent": "eo1-gallery-sync"})
                    for _ in range(59):
                        m2, f2, _ = gs.from_server(cfg)
                        self.assertIsNone(m2)
                        self.assertIsNone(f2)
                    opt_sent, opt_recv, opt_conns = srv.wire.client_sent, srv.wire.client_recv, srv.wire.connections

                # Verify bug fix: User-Agent is now actually sent!
                self.assertEqual(state["headers"][0].get("User-Agent"), "eo1-gallery-sync")
                self.assertIn("gzip", state["headers"][0].get("Accept-Encoding", "").lower())
                self.assertEqual(state["headers"][1].get("If-None-Match"), '"lan-pl-v1"')
                self.assertEqual(opt_conns, 1)
                self.assertLess(opt_sent + opt_recv, (base_sent + base_recv) * 0.15)

                BENCH_RESULTS.append((
                    "LAN server 60 idle polls (100 items)",
                    base_sent, base_recv, opt_sent, opt_recv,
                    f"conns {base_conns}->{opt_conns}",
                ))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_04_http_pool_reconnect_redirect_and_urlopen_mock_compat(self):
        calls = {"n": 0, "redir_auth": None}

        class EdgeHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                calls["n"] += 1
                if self.path == "/drop-second" and calls["n"] == 2:
                    # Simulate server closing idle keep-alive socket abruptly
                    self.close_connection = True
                    return
                if self.path == "/redir":
                    self.send_response(302)
                    self.send_header("Location", "/target")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/target":
                    calls["redir_auth"] = self.headers.get("Authorization")
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, port = _start_server(EdgeHandler)
        try:
            url_drop = f"http://127.0.0.1:{port}/drop-second"
            self.assertEqual(gs.get(url_drop, {}), b'{"ok":true}')
            # Second request hits abrupt disconnect on pooled conn -> 1x auto-reconnect succeeds!
            self.assertEqual(gs.get(url_drop, {}), b'{"ok":true}')
            self.assertEqual(calls["n"], 3)

            # Same-host redirect preserves Authorization
            self.assertEqual(gs.get(f"http://127.0.0.1:{port}/redir", {"Authorization": "Bearer abc"}), b'{"ok":true}')
            self.assertEqual(calls["redir_auth"], "Bearer abc")

            # Patched urllib.request.urlopen compatibility
            fake_resp = mock.MagicMock()
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.headers = {"Content-Encoding": "gzip"}
            fake_resp.read.return_value = gzip.compress(b'{"mocked":1}')
            with mock.patch.object(urllib.request, "urlopen", return_value=fake_resp) as m_open:
                out = gs.get("http://example.invalid/test", {"Accept": "application/json"})
                self.assertEqual(out, b'{"mocked":1}')
                self.assertEqual(m_open.call_count, 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_05_gallery_build_artifact_size_savings(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "repo")
            out_opt = os.path.join(d, "out_opt")
            os.makedirs(os.path.join(repo, "images", "Album"))
            os.makedirs(os.path.join(repo, "videos"))

            # Realistic high-res photo (2160x3240) + tiny photo (400x300)
            hi_path = os.path.join(repo, "images", "Album", "photo_hi.png")
            lo_path = os.path.join(repo, "images", "Album", "photo_tiny.png")
            with open(hi_path, "wb") as f:
                f.write(_make_photo_bytes(2160, 3240, seed=11, fmt="PNG"))
            with open(lo_path, "wb") as f:
                f.write(_make_photo_bytes(400, 300, seed=12, fmt="PNG"))

            rc = gb.main(repo, out_opt)
            self.assertEqual(rc, 0)

            man_path = os.path.join(out_opt, "manifest.json")
            man_raw = open(man_path, "rb").read()
            man = json.loads(man_raw)
            self.assertEqual(len(man["items"]), 2)
            # Compact JSON check: no indent newlines
            self.assertNotIn(b"\n ", man_raw)

            by_src = {it["source"]: it for it in man["items"]}
            hi_out = os.path.join(out_opt, by_src["images/Album/photo_hi.png"]["file"])
            lo_out = os.path.join(out_opt, by_src["images/Album/photo_tiny.png"]["file"])

            im_hi = Image.open(hi_out)
            im_lo = Image.open(lo_out)
            self.assertEqual(im_hi.size, (1080, 1620))
            self.assertTrue(im_hi.info.get("progressive"), "expected progressive JPEG")
            # Tiny image must NOT be upscaled!
            self.assertEqual(im_lo.size, (400, 300))

            # Compare against baseline build_image (Q92, subsampling=0, upscaling) + pretty manifest
            base_hi = io.BytesIO()
            im_hi.save(base_hi, "JPEG", quality=92, subsampling=0, optimize=True)
            im_lo_up = Image.open(lo_path).convert("RGB").resize((1080, 810), Image.LANCZOS)
            base_lo = io.BytesIO()
            im_lo_up.save(base_lo, "JPEG", quality=92, subsampling=0, optimize=True)

            # Also compare realistic 120-item manifest.json pretty (indent=1) vs compact
            big_man = _sample_github_manifest(120)
            base_man_bytes = len(json.dumps(big_man, indent=1, ensure_ascii=False).encode())
            opt_man_bytes = len(json.dumps(big_man, separators=(",", ":"), ensure_ascii=False).encode())

            base_total = len(base_hi.getvalue()) + len(base_lo.getvalue()) + base_man_bytes
            opt_total = os.path.getsize(hi_out) + os.path.getsize(lo_out) + opt_man_bytes
            self.assertLess(opt_total, base_total * 0.90)
            self.assertLess(os.path.getsize(lo_out), len(base_lo.getvalue()) * 0.30)
            self.assertLess(opt_man_bytes, base_man_bytes * 0.90)

            # Verify build_video ffmpeg flags preserve i.MX6 VPU Main@4.1 yuv420p +faststart and full CRF 19 quality
            recorded_cmds = []

            def fake_run(cmd, **kwargs):
                recorded_cmds.append(cmd)
                # Touch expected output file
                out_file = cmd[-1]
                with open(out_file, "wb") as f:
                    f.write(b"fake")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(gb, "probe", return_value=(1920, 1080, 15.0, 30.0)), \
                 mock.patch.object(gb.subprocess, "run", side_effect=fake_run):
                gb.build_video("in.mp4", os.path.join(d, "out.mp4"), os.path.join(d, "poster.jpg"))
            vid_cmd, poster_cmd = recorded_cmds[0], recorded_cmds[1]
            for flag, val in [("-profile:v", "main"), ("-level:v", "4.1"), ("-pix_fmt", "yuv420p"),
                              ("-movflags", "+faststart"), ("-crf", "19"), ("-maxrate", "10M"),
                              ("-bufsize", "20M"), ("-g", "60")]:
                idx = vid_cmd.index(flag)
                self.assertEqual(vid_cmd[idx + 1], val)
            p_idx = poster_cmd.index("-q:v")
            self.assertEqual(poster_cmd[p_idx + 1], "3")

            BENCH_RESULTS.append((
                "gallery-template/build.py (2 imgs + 120-item manifest)",
                0, base_total, 0, opt_total,
                f"hi {len(base_hi.getvalue())}->{os.path.getsize(hi_out)}B, tiny {len(base_lo.getvalue())}->{os.path.getsize(lo_out)}B, man {base_man_bytes}->{opt_man_bytes}B",
            ))

    def test_06_git_update_blobless_incremental_fallback_and_ssh_controlmaster(self):
        # 1. Verify SSH ControlMaster in git_sync
        seen_envs = []

        def fake_git_update(git_fn, url, branch):
            # Trigger one subprocess.run call via git_fn to capture GIT_SSH_COMMAND
            git_fn("status", check=False)
            return False

        with tempfile.TemporaryDirectory() as d:
            dk = os.path.join(d, "deploy")
            kh = os.path.join(d, "known")
            open(dk, "wb").write(b"KEY")
            open(kh, "wb").write(b"KNOWN")
            with mock.patch.object(gs, "DEPLOY_KEY", dk), \
                 mock.patch.object(gs, "KNOWN_HOSTS", kh), \
                 mock.patch.object(gs, "git_update", side_effect=fake_git_update), \
                 mock.patch.object(gs.subprocess, "run",
                                   side_effect=lambda *a, **kw: (seen_envs.append(kw.get("env", {})),
                                                                 subprocess.CompletedProcess(a[0], 0, "", ""))[1]):
                try:
                    gs.git_sync({"github_repo": "owner/repo", "github_branch": "eo1"})
                except PermissionError:
                    # Non-root may not be able to write /run/eo1-github-key; inspect source fallback
                    pass
        if seen_envs:
            ssh_cmd = seen_envs[0].get("GIT_SSH_COMMAND", "")
            self.assertIn("ControlMaster=auto", ssh_cmd)
            self.assertIn("ControlPath=/run/eo1-git-ssh-%r@%h:%p", ssh_cmd)
            self.assertIn("ControlPersist=30", ssh_cmd)
        else:
            src = open(os.path.join(EO1_LIB, "gallery-sync.py"), encoding="utf-8").read()
            self.assertIn("ControlMaster=auto -o ControlPath=/run/eo1-git-ssh-%%r@%%h:%%p -o ControlPersist=30", src)

        # 2. Mocked git test: verify --filter=blob:none --no-tags, selective checkout, deletion, and fallback on error
        with tempfile.TemporaryDirectory() as d:
            store = os.path.join(d, "git")
            os.makedirs(os.path.join(store, ".git", "objects"), exist_ok=True)
            os.makedirs(os.path.join(store, "img"), exist_ok=True)
            open(os.path.join(store, "img", "keep.jpg"), "wb").write(b"KEEP" * 100)
            open(os.path.join(store, "img", "old.jpg"), "wb").write(b"OLD" * 100)
            open(os.path.join(store, "manifest.json"), "wb").write(b'{"v":1}')
            with open(os.path.join(store, gs.GIT_BLOBS_NAME), "w") as f:
                json.dump({
                    "img/keep.jpg": {"oid": "oid_keep", "size": 400},
                    "img/old.jpg": {"oid": "oid_old", "size": 300},
                    "manifest.json": {"oid": "oid_man1", "size": 7},
                }, f)

            calls = []

            def fake_git(*args, check=True):
                calls.append(args)
                if args[:2] == ("config", "--get"):
                    return "git@github.com:o/r.git"
                if args[0] == "ls-remote":
                    return "sha22222222222222222222222222222222222222\trefs/heads/eo1\n"
                if args[:3] == ("rev-parse", "-q", "--verify"):
                    return "sha11111111111111111111111111111111111111"
                if args[0] == "fetch":
                    return ""
                if args == ("rev-parse", "FETCH_HEAD"):
                    return "sha22222222222222222222222222222222222222"
                if args[:3] == ("ls-tree", "-r", "-z"):
                    return (
                        "100644 blob oid_keep\timg/keep.jpg\x00"
                        "100644 blob oid_new\timg/new.jpg\x00"
                        "100644 blob oid_man2\tmanifest.json\x00"
                    )
                if args[:2] == ("checkout", "FETCH_HEAD"):
                    for p in args[3:]:
                        full = os.path.join(store, p)
                        os.makedirs(os.path.dirname(full), exist_ok=True)
                        open(full, "wb").write(b"UPDATED:" + p.encode())
                    return ""
                if args[0] == "update-ref":
                    return ""
                raise AssertionError(f"unexpected mock git call: {args}")

            with mock.patch.object(gs, "GIT_STORE", store), \
                 mock.patch.object(gs, "GIT_ENOSPC", os.path.join(d, "enospc")):
                self.assertTrue(gs.git_update(fake_git, "git@github.com:o/r.git", "eo1"))

            fetch_calls = [c for c in calls if c[0] == "fetch"]
            self.assertEqual(len(fetch_calls), 1)
            self.assertIn("--filter=blob:none", fetch_calls[0])
            self.assertIn("--no-tags", fetch_calls[0])
            co_calls = [c for c in calls if c[0] == "checkout"]
            self.assertEqual(len(co_calls), 1)
            # Only img/new.jpg and manifest.json checked out (img/keep.jpg NOT re-fetched!), manifest.json last
            self.assertEqual(list(co_calls[0][3:]), ["img/new.jpg", "manifest.json"])
            self.assertFalse(os.path.exists(os.path.join(store, "img", "old.jpg")))
            self.assertTrue(os.path.exists(os.path.join(store, "img", "keep.jpg")))
            self.assertTrue(os.path.exists(os.path.join(store, "img", "new.jpg")))

            # Fallback test when --filter=blob:none fails
            fb_calls = []

            def failing_filter_git(*args, check=True):
                fb_calls.append(args)
                if args[:2] == ("config", "--get"):
                    return "git@github.com:o/r.git"
                if args[0] == "ls-remote":
                    return "sha33333333333333333333333333333333333333\trefs/heads/eo1\n"
                if args[:3] == ("rev-parse", "-q", "--verify"):
                    return "sha22222222222222222222222222222222222222"
                if args[0] == "fetch" and "--filter=blob:none" in args:
                    raise RuntimeError("git fetch: server does not support filter")
                if args[0] == "fetch":
                    return ""
                if args == ("rev-parse", "FETCH_HEAD"):
                    return "sha33333333333333333333333333333333333333"
                if args[:2] == ("config", "--unset"):
                    return ""
                if args[0] == "-c" and args[2] == "checkout":
                    return ""
                if args[0] == "clean":
                    return ""
                if args[:3] == ("ls-tree", "-r", "-z"):
                    return "100644 blob oid_keep\timg/keep.jpg\x00"
                raise AssertionError(f"unexpected fallback git call: {args}")

            with mock.patch.object(gs, "GIT_STORE", store), \
                 mock.patch.object(gs, "GIT_ENOSPC", os.path.join(d, "enospc")):
                self.assertTrue(gs.git_update(failing_filter_git, "git@github.com:o/r.git", "eo1"))
            fb_fetches = [c for c in fb_calls if c[0] == "fetch"]
            self.assertEqual(len(fb_fetches), 2)
            self.assertIn("--filter=blob:none", fb_fetches[0])
            self.assertNotIn("--filter=blob:none", fb_fetches[1])
            self.assertIn("--no-tags", fb_fetches[1])

        # 3. Real local bare Git repository benchmark (baseline full shallow fetch vs incremental blobless fetch)
        with tempfile.TemporaryDirectory() as d:
            bare = os.path.join(d, "remote.git")
            work = os.path.join(d, "work")
            store = os.path.join(d, "store")
            subprocess.run(["git", "init", "--bare", "-q", bare], check=True)
            subprocess.run(["git", "-C", bare, "config", "uploadpack.allowFilter", "true"], check=True)
            subprocess.run(["git", "init", "-q", work], check=True)
            subprocess.run(["git", "-C", work, "config", "user.email", "t@eo1"], check=True)
            subprocess.run(["git", "-C", work, "config", "user.name", "EO1"], check=True)
            os.makedirs(os.path.join(work, "img"))
            rng = random.Random(99)
            # 10 incompressible ~100 KB blobs (~1 MB total gallery)
            for i in range(10):
                with open(os.path.join(work, "img", f"p{i:02d}.jpg"), "wb") as f:
                    f.write(rng.randbytes(100_000))
            with open(os.path.join(work, "manifest.json"), "w") as f:
                json.dump({"version": 1, "control": {"brightness": 50}}, f)
            subprocess.run(["git", "-C", work, "add", "."], check=True)
            subprocess.run(["git", "-C", work, "commit", "-q", "-m", "build 1"], check=True)
            subprocess.run(["git", "-C", work, "push", "-q", bare, "HEAD:refs/heads/eo1"], check=True)

            def real_git(*a, check=True):
                r = subprocess.run(["git", "-C", store] + list(a), capture_output=True, text=True, timeout=60)
                if check and r.returncode:
                    raise RuntimeError(f"git {a[0]}: {r.stderr.strip()}")
                return r.stdout.strip()

            url = "file://" + bare
            with mock.patch.object(gs, "GIT_STORE", store), \
                 mock.patch.object(gs, "GIT_ENOSPC", os.path.join(d, "enospc")):
                # Initial full sync
                self.assertTrue(gs.git_update(real_git, url, "eo1"))
                base_obj_bytes = sum(
                    os.path.getsize(os.path.join(r, fn))
                    for r, _, fs in os.walk(os.path.join(store, ".git", "objects"))
                    for fn in fs
                )
                # Idle poll -> False
                self.assertFalse(gs.git_update(real_git, url, "eo1"))

                # New orphan commit (just like gallery-template CI!) changing ONLY manifest.json (control.json edit)
                # and deleting p09.jpg
                os.remove(os.path.join(work, "img", "p09.jpg"))
                with open(os.path.join(work, "manifest.json"), "w") as f:
                    json.dump({"version": 1, "control": {"brightness": 80}}, f)
                subprocess.run(["git", "-C", work, "checkout", "--orphan", "eo1-v2", "-q"], check=True)
                subprocess.run(["git", "-C", work, "add", "-A"], check=True)
                subprocess.run(["git", "-C", work, "commit", "-q", "-m", "build 2"], check=True)
                subprocess.run(["git", "-C", work, "push", "-q", "-f", bare, "HEAD:refs/heads/eo1"], check=True)

                # Incremental blobless sync!
                self.assertTrue(gs.git_update(real_git, url, "eo1"))
                opt_obj_bytes = sum(
                    os.path.getsize(os.path.join(r, fn))
                    for r, _, fs in os.walk(os.path.join(store, ".git", "objects"))
                    for fn in fs
                )
                # Verify working tree matches build 2 accurately
                self.assertFalse(os.path.exists(os.path.join(store, "img", "p09.jpg")))
                self.assertTrue(os.path.exists(os.path.join(store, "img", "p00.jpg")))
                self.assertEqual(json.load(open(os.path.join(store, "manifest.json")))["control"]["brightness"], 80)
                # Subsequent idle poll returns False immediately (HEAD was updated!)
                self.assertFalse(gs.git_update(real_git, url, "eo1"))
                self.assertLess(opt_obj_bytes, base_obj_bytes * 0.05)

                BENCH_RESULTS.append((
                    "Git SSH incremental update (1 MB gallery, control edit)",
                    0, base_obj_bytes, 0, opt_obj_bytes,
                    f"objects {base_obj_bytes}->{opt_obj_bytes}B",
                ))

    def test_07_main_304_zero_writes_and_failed_etag_invalidation(self):
        img_bytes = b"\xff\xd8\xff\xe0" + b"X" * 128
        sha = hashlib.sha256(img_bytes).hexdigest()
        manifest = {
            "version": 1,
            "items": [{"id": "a1", "type": "image", "file": "img/a1.jpg", "file_sha256": sha, "file_size": len(img_bytes)}],
        }
        state = {"fail_img": False, "reqs": []}

        class MainHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                state["reqs"].append(self.path)
                if "manifest.json" in self.path:
                    if self.headers.get("If-None-Match") == '"m-etag"':
                        self.send_response(304)
                        self.send_header("ETag", '"m-etag"')
                        self.end_headers()
                        return
                    body = gzip.compress(json.dumps(manifest).encode())
                    self.send_response(200)
                    self.send_header("ETag", '"m-etag"')
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    if state["fail_img"]:
                        self.send_response(500)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(img_bytes)))
                    self.end_headers()
                    self.wfile.write(img_bytes)

        srv, port = _start_server(MainHandler)
        try:
            with tempfile.TemporaryDirectory() as d:
                root = os.path.join(d, "gallery")
                store = os.path.join(root, "eo1-gallery")
                os.makedirs(store)
                tok = os.path.join(d, "tok")
                open(tok, "w").write("ghp_main")
                etag_file = os.path.join(d, "etag.json")
                cfg = {"github_repo": "o/r", "github_branch": "eo1"}

                with mock.patch.object(gs, "conf", return_value=cfg), \
                     mock.patch.object(gs, "GITHUB_API", f"http://127.0.0.1:{port}"), \
                     mock.patch.object(gs, "TOKEN", tok), \
                     mock.patch.object(gs, "DEPLOY_KEY", os.path.join(d, "no-deploy")), \
                     mock.patch.object(gs, "IMMICH_KEY", os.path.join(d, "no-immich")), \
                     mock.patch.object(gs, "ROOT", root), \
                     mock.patch.object(gs, "STORE", store), \
                     mock.patch.object(gs, "GIT_STORE", os.path.join(root, "eo1-github")), \
                     mock.patch.object(gs, "ACTIVE", os.path.join(root, "active")), \
                     mock.patch.object(gs, "INDEX", os.path.join(store, ".index.json")), \
                     mock.patch.object(gs, "ETAG_CACHE", etag_file), \
                     mock.patch.object(gs.os.path, "ismount", return_value=True), \
                     mock.patch.object(gs, "notify_player") as m_notify:
                    # 1. Partial failure (image 500) must invalidate ETag so next poll retries!
                    state["fail_img"] = True
                    self.assertEqual(gs.main(), 1)
                    self.assertFalse(os.path.exists(etag_file))

                    # 2. Image succeeds -> downloads image, writes manifest, caches ETag
                    state["fail_img"] = False
                    self.assertEqual(gs.main(), 0)
                    self.assertTrue(os.path.exists(etag_file))
                    man_path = os.path.join(store, "manifest.json")
                    mtime1 = os.stat(man_path).st_mtime_ns
                    notify_count = m_notify.call_count

                    # 3. Subsequent idle poll -> 304 Not Modified -> zero disk writes, no notify!
                    self.assertEqual(gs.main(), 0)
                    self.assertEqual(os.stat(man_path).st_mtime_ns, mtime1)
                    self.assertEqual(m_notify.call_count, notify_count)
        finally:
            srv.shutdown()
            srv.server_close()


def print_summary():
    print("\n=== WIRE-BYTE BENCHMARK SUMMARY ===")
    for name, b_s, b_r, o_s, o_r, note in BENCH_RESULTS:
        b_t = b_s + b_r
        o_t = o_s + o_r
        pct = (1.0 - o_t / b_t) * 100.0 if b_t else 0.0
        print(
            f"- {name}:\n"
            f"    baseline : sent={b_s:,} B, recv={b_r:,} B, total={b_t:,} B\n"
            f"    optimized: sent={o_s:,} B, recv={o_r:,} B, total={o_t:,} B  (-{pct:.1f}%) [{note}]"
        )


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(WireSyncTests)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    print_summary()
    sys.exit(0 if res.wasSuccessful() else 1)
