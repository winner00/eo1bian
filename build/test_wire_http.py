#!/usr/bin/env python3
"""Integration tests and real loopback raw wire-byte benchmark for EO1bian HTTP/agent/control.html optimizations.

Run: python3 build/test_wire_http.py
"""
import base64
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from PIL import Image, ImageChops

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EO1_LIB = os.path.join(REPO, "overlay", "usr", "local", "lib", "eo1")
SHARE_DIR = os.path.join(REPO, "overlay", "usr", "share", "eo1")
FONT_DIR = os.path.join(REPO, "overlay", "usr", "share", "fonts", "truetype", "eo1bian")
if EO1_LIB not in sys.path:
    sys.path.insert(0, EO1_LIB)


def load_mod(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


agent_mod = load_mod("agent_wire_http", os.path.join(EO1_LIB, "agent.py"))


class WireClient:
    """Minimal raw-socket HTTP client that counts exact wire bytes sent & received and supports Keep-Alive."""

    def __init__(self, host, port, http_version="HTTP/1.1", keep_alive=True):
        self.host = host
        self.port = port
        self.http_version = http_version
        self.keep_alive = keep_alive
        self.sock = None
        self.buf = bytearray()
        self.sent = 0
        self.recv = 0
        self.connections = 0

    def _connect(self):
        if self.sock is None:
            self.sock = socket.create_connection((self.host, self.port), timeout=10)
            self.buf.clear()
            self.connections += 1

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
            self.buf.clear()

    def _recv_more(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            return False
        self.recv += len(chunk)
        self.buf.extend(chunk)
        return True

    def request(self, method, path, headers=None, body=b""):
        self._connect()
        hdrs = {"Host": f"{self.host}:{self.port}"}
        if headers:
            hdrs.update(headers)
        if not self.keep_alive:
            hdrs.setdefault("Connection", "close")
        if body:
            hdrs.setdefault("Content-Length", str(len(body)))
        head = f"{method} {path} {self.http_version}\r\n" + "".join(
            f"{k}: {v}\r\n" for k, v in hdrs.items()
        ) + "\r\n"
        raw_req = head.encode("latin-1") + body
        try:
            self.sock.sendall(raw_req)
        except OSError:
            self.close()
            self._connect()
            self.sock.sendall(raw_req)
        self.sent += len(raw_req)

        # Read status line + headers
        while b"\r\n\r\n" not in self.buf:
            if not self._recv_more():
                raise EOFError("Connection closed before headers completed")
        sep = self.buf.index(b"\r\n\r\n")
        raw_head = bytes(self.buf[:sep])
        del self.buf[:sep + 4]

        lines = raw_head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ", 2)
        proto = parts[0]
        status = int(parts[1])
        resp_hdrs = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                resp_hdrs[k.strip().lower()] = v.strip()

        if "content-length" in resp_hdrs:
            clen = int(resp_hdrs["content-length"])
            while len(self.buf) < clen:
                if not self._recv_more():
                    raise EOFError("Connection closed before body completed")
            resp_body = bytes(self.buf[:clen])
            del self.buf[:clen]
        elif status in (204, 304):
            resp_body = b""
        else:
            while self._recv_more():
                pass
            resp_body = bytes(self.buf)
            self.buf.clear()

        conn_hdr = resp_hdrs.get("connection", "").lower()
        if not self.keep_alive or conn_hdr == "close" or (proto == "HTTP/1.0" and conn_hdr != "keep-alive"):
            self.close()

        return status, resp_hdrs, resp_body


def _make_photo_jpeg(w, h, seed, quality=90, progressive=False, optimize=False):
    """Generate a realistic photographic gradient+texture RGB JPEG fast using Pillow's C routines."""
    grad_v = Image.linear_gradient("L").resize((w, h))
    grad_h = grad_v.transpose(Image.Transpose.ROTATE_90).resize((w, h))
    noise = Image.effect_noise((w, h), 28).convert("L")
    r = ImageChops.blend(grad_h, noise, 0.25 + (seed % 5) * 0.05)
    g = ImageChops.blend(grad_v, noise, 0.25 + ((seed * 3) % 5) * 0.05)
    b = ImageChops.blend(ImageChops.invert(grad_h), grad_v, 0.4 + (seed % 4) * 0.1)
    im = Image.merge("RGB", (r, g, b))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=optimize, progressive=progressive)
    return buf.getvalue()


class _AgentFixture:
    """Starts a real loopback ThreadingHTTPServer running agent_mod.H with isolated temp storage."""

    def __init__(self, n_uploads=30, n_album_items=40):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.uploads = os.path.join(self.root, "uploads")
        self.sheets = os.path.join(self.root, "sheets")
        self.settings_path = os.path.join(self.root, "settings.json")
        self.hidden_path = os.path.join(self.root, "hidden.json")
        os.makedirs(self.uploads, exist_ok=True)
        os.makedirs(self.sheets, exist_ok=True)

        idx = []
        base_id = 1700000000000
        for i in range(max(n_uploads, n_album_items)):
            uid = str(base_id + i)
            jpg = _make_photo_jpeg(360, 640, i + 1, quality=88)
            with open(os.path.join(self.uploads, uid + ".jpg"), "wb") as f:
                f.write(jpg)
            entry = {
                "id": uid,
                "title": f"Gallery Artwork Number {i + 1:02d}",
                "artist": f"Artist {i % 7 + 1} · 2026",
                "album": "Travel" if i < n_album_items else "Other",
                "added": 1700000000 + i,
            }
            if i < n_uploads or i < n_album_items:
                idx.append(entry)
        self.upload_entries = idx[:n_uploads]
        self.all_entries = idx
        with open(os.path.join(self.uploads, "index.json"), "w", encoding="utf-8") as f:
            json.dump(self.all_entries, f)
        with open(self.settings_path, "w", encoding="utf-8") as f:
            json.dump({"titles": True, "font": "sans", "edges": "blur", "rotate": 90, "interval": 60}, f)
        with open(self.hidden_path, "w", encoding="utf-8") as f:
            json.dump([{"id": f"local-up-{base_id}", "title": "Hidden One", "at": 1700000000}], f)

        self.shot_270_opt = _make_photo_jpeg(270, 480, 99, quality=70, optimize=True, progressive=True)
        self.shot_270_raw = _make_photo_jpeg(270, 480, 99, quality=70, optimize=False, progressive=False)
        self.shot_1080_opt = _make_photo_jpeg(1080, 1920, 99, quality=85, optimize=True, progressive=True)
        self.shot_1080_raw = _make_photo_jpeg(1080, 1920, 99, quality=85, optimize=False, progressive=False)

        self.patches = []
        self.srv = None
        self.thread = None

    def _fake_panel_shot(self, w, quality, jpeg, c):
        return self.shot_1080_opt if w >= 600 else self.shot_270_opt

    def __enter__(self):
        agent_mod._STATIC_CACHE.clear()
        page_files = {
            "/manifest.webmanifest": (os.path.join(SHARE_DIR, "manifest.webmanifest"), "application/manifest+json"),
            "/icon.svg": (os.path.join(SHARE_DIR, "icon.svg"), "image/svg+xml"),
            "/icon.png": (os.path.join(SHARE_DIR, "icon.png"), "image/png"),
        }
        self.patches = [
            mock.patch.object(agent_mod, "CONTROL_PAGE", os.path.join(SHARE_DIR, "control.html")),
            mock.patch.object(agent_mod, "SETUP_PAGE", os.path.join(SHARE_DIR, "setup.html")),
            mock.patch.object(agent_mod, "PC_PAGE", os.path.join(SHARE_DIR, "pc.html")),
            mock.patch.object(agent_mod, "PAGE_FILES", page_files),
            mock.patch.object(agent_mod, "FONT_DIR", FONT_DIR),
            mock.patch.object(agent_mod, "UPLOADS", self.uploads),
            mock.patch.object(agent_mod, "SHEET_DIR", self.sheets),
            mock.patch.object(agent_mod, "SETTINGS", self.settings_path),
            mock.patch.object(agent_mod, "HIDDEN", self.hidden_path),
            mock.patch.object(agent_mod, "conf", return_value={"token": "eo1", "server": "", "rotate": "90", "source": "auto"}),
            mock.patch.object(agent_mod, "wifi_status", return_value={"connected": True, "ssid": "HomeWiFi", "signal": 82, "ip": "192.168.1.50"}),
            mock.patch.object(agent_mod, "ntp_synced", return_value=True),
            mock.patch.object(agent_mod, "screen_is_on", return_value=True),
            mock.patch.object(agent_mod, "current_brightness", return_value=180),
            mock.patch.object(agent_mod, "night_cap", return_value=255),
            mock.patch.object(agent_mod, "cpu_temp", return_value=48.5),
            mock.patch.object(agent_mod, "gallery_space", return_value={"totalMB": 8192, "freeMB": 6144}),
            mock.patch.object(agent_mod, "ts_status", return_value={"state": "off"}),
            mock.patch.object(agent_mod, "native_player", return_value=12345),
            mock.patch.object(agent_mod, "player_status", return_value={"id": "local-up-1700000000001", "title": "Gallery Artwork Number 02", "type": "image", "showing": "image"}),
            mock.patch.object(agent_mod, "panel_shot", side_effect=self._fake_panel_shot),
            mock.patch.object(agent_mod, "player_local_cmd"),
            mock.patch.object(agent_mod, "dismiss_qr"),
            mock.patch.object(agent_mod, "end_welcome"),
            mock.patch.object(agent_mod, "set_brightness", return_value=["bl=180/255"]),
            mock.patch.object(agent_mod, "manual_screen"),
            mock.patch.object(agent_mod.ntfyremote, "info", return_value={"paired": True, "watching": False, "server": "https://ntfy.zap.pm", "link": "https://eo1bian.github.io/remote/#k=testkey1234567890&t=eo1-test&s=https://ntfy.zap.pm"}),
            mock.patch.object(agent_mod.pairing, "listing", return_value=[]),
            mock.patch.object(agent_mod.subprocess, "run", return_value=mock.Mock(
                returncode=0,
                stdout=json.dumps({"available": False, "current": "v1.0.0", "latest": "v1.0.0", "notes": ""}),
                stderr="",
            )),
        ]
        for p in self.patches:
            p.start()
        ThreadingHTTPServer.daemon_threads = True
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), agent_mod.H)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()


class WireHttpIntegrationTests(unittest.TestCase):
    def test_keep_alive_gzip_etag_and_cache_control(self):
        with _AgentFixture(n_uploads=4, n_album_items=4) as fx:
            c = WireClient("127.0.0.1", fx.port)
            try:
                # 1. Control page: HTTP/1.1 Keep-Alive, gzip, ETag, Cache-Control: no-cache
                st, h1, b1 = c.request("GET", "/", {"Accept-Encoding": "gzip"})
                self.assertEqual(st, 200)
                self.assertEqual(h1.get("content-encoding"), "gzip")
                self.assertEqual(h1.get("cache-control"), "no-cache")
                self.assertIn("accept-encoding", h1.get("vary", "").lower())
                self.assertEqual(h1.get("keep-alive"), "timeout=15")
                self.assertIn("etag", h1)
                raw_html = gzip.decompress(b1)
                self.assertLess(len(b1), len(raw_html) * 0.4)
                self.assertIn(b"<!doctype html>", raw_html)

                # Same TCP socket: revalidate with quoted, weak, and comma-separated ETag -> 304
                etag = h1["etag"]
                for inm in (etag, f"W/{etag}", f'"other", {etag}, "another"'):
                    st304, h304, b304 = c.request("GET", "/", {"Accept-Encoding": "gzip", "If-None-Match": inm})
                    self.assertEqual(st304, 304, msg=inm)
                    self.assertEqual(b304, b"")
                    self.assertEqual(h304.get("content-length"), "0")
                    self.assertEqual(h304.get("etag"), etag)
                    self.assertEqual(h304.get("cache-control"), "no-cache")

                # Plain (no Accept-Encoding: gzip) returns uncompressed bytes
                st_p, hp, bp = c.request("GET", "/")
                self.assertEqual(st_p, 200)
                self.assertNotIn("content-encoding", hp)
                self.assertEqual(bp, raw_html)

                # 2. Static immutable assets: manifest, icon.svg (gzipped), icon.png (NEVER gzipped)
                st_m, hm, _ = c.request("GET", "/manifest.webmanifest", {"Accept-Encoding": "gzip"})
                self.assertEqual(st_m, 200)
                self.assertEqual(hm.get("cache-control"), "public, max-age=604800, immutable")
                self.assertIn("etag", hm)

                st_i, hi, bi = c.request("GET", "/icon.png", {"Accept-Encoding": "gzip"})
                self.assertEqual(st_i, 200)
                self.assertNotIn("content-encoding", hi)  # NEVER gzip image/png
                self.assertEqual(hi.get("cache-control"), "public, max-age=604800, immutable")
                self.assertLess(len(bi), 8000)  # quantized PNG

                # 3. Preview fonts vs full fonts + fallback
                st_pf, hpf, bpf = c.request("GET", "/fonts/preview/preview-Inter-Medium.ttf", {"Accept-Encoding": "gzip"})
                self.assertEqual(st_pf, 200)
                self.assertEqual(hpf.get("cache-control"), "public, max-age=604800, immutable")
                self.assertIn("etag", hpf)
                pf_raw = gzip.decompress(bpf) if hpf.get("content-encoding") == "gzip" else bpf
                self.assertLess(len(pf_raw), 4000)

                st_ff, hff, bff = c.request("GET", "/fonts/Inter-Medium.ttf", {"Accept-Encoding": "gzip"})
                self.assertEqual(st_ff, 200)
                ff_raw = gzip.decompress(bff) if hff.get("content-encoding") == "gzip" else bff
                self.assertGreater(len(ff_raw), 200000)

                # 4. uploadThumb: never gzipped, immutable private cache, ETag -> 304
                uid = fx.all_entries[0]["id"]
                st_t, ht, bt = c.request("GET", f"/?cmd=uploadThumb&id={uid}&token=eo1", {"Accept-Encoding": "gzip"})
                self.assertEqual(st_t, 200)
                self.assertNotIn("content-encoding", ht)
                self.assertEqual(ht.get("cache-control"), "private, max-age=31536000, immutable")
                self.assertIn("etag", ht)
                self.assertTrue(bt.startswith(b"\xff\xd8"))
                st_t304, _, bt304 = c.request("GET", f"/?cmd=uploadThumb&id={uid}&token=eo1", {"If-None-Match": ht["etag"]})
                self.assertEqual(st_t304, 304)
                self.assertEqual(bt304, b"")

                # 5. QR PNG: 1-bit PNG, never gzipped, cached with ETag -> 304
                st_q, hq, bq = c.request("GET", "/?cmd=liveRemote&value=link&qr=1&token=eo1", {"Accept-Encoding": "gzip"})
                self.assertEqual(st_q, 200)
                self.assertNotIn("content-encoding", hq)
                self.assertEqual(hq.get("cache-control"), "private, max-age=86400")
                self.assertIn("etag", hq)
                self.assertLess(len(bq), 1500)
                with Image.open(io.BytesIO(bq)) as qim:
                    self.assertEqual(qim.mode, "1")
                st_q304, _, _ = c.request("GET", "/?cmd=liveRemote&value=link&qr=1&token=eo1", {"If-None-Match": hq["etag"]})
                self.assertEqual(st_q304, 304)

                # 6. OPTIONS includes Content-Length: 0
                st_o, ho, bo = c.request("OPTIONS", "/")
                self.assertEqual(st_o, 204)
                self.assertEqual(ho.get("content-length"), "0")
                self.assertEqual(bo, b"")

                # All 13+ requests above reused a SINGLE TCP connection!
                self.assertEqual(c.connections, 1)

                # 7. Error response includes Content-Length and Connection: close
                st_e, he, be = c.request("GET", "/?cmd=version&token=wrong")
                self.assertEqual(st_e, 403)
                self.assertEqual(int(he.get("content-length", "-1")), len(be))
                self.assertEqual(he.get("connection"), "close")
            finally:
                c.close()

    def test_preview_font_fallback_when_missing(self):
        with tempfile.TemporaryDirectory() as d:
            # Copy only full Jost-Medium.ttf, omitting preview-Jost-Medium.ttf
            src = os.path.join(FONT_DIR, "Jost-Medium.ttf")
            with open(src, "rb") as f_in, open(os.path.join(d, "Jost-Medium.ttf"), "wb") as f_out:
                f_out.write(f_in.read())
            with _AgentFixture(n_uploads=1, n_album_items=1) as fx, \
                 mock.patch.object(agent_mod, "FONT_DIR", d):
                c = WireClient("127.0.0.1", fx.port)
                try:
                    st, _, body = c.request("GET", "/fonts/preview/preview-Jost-Medium.ttf")
                    self.assertEqual(st, 200)
                    self.assertEqual(len(body), os.path.getsize(src))
                    # Traversal / unknown font must 404
                    st_bad, _, _ = c.request("GET", "/fonts/preview/../../etc/passwd")
                    self.assertEqual(st_bad, 404)
                finally:
                    c.close()

    def test_device_info_preserves_measure_boot_json_spacing(self):
        with _AgentFixture(n_uploads=1, n_album_items=1) as fx:
            c = WireClient("127.0.0.1", fx.port)
            try:
                st, _, body = c.request("GET", "/?cmd=deviceInfo&token=eo1")
                self.assertEqual(st, 200)
                # build/measure-boot.sh:20 greps for exact '"pageHello": true'
                self.assertIn(b'"pageHello": true', body)
            finally:
                c.close()

    def test_slim_status_since_rev_and_backwards_compat(self):
        with _AgentFixture(n_uploads=15, n_album_items=15) as fx:
            c = WireClient("127.0.0.1", fx.port)
            try:
                # Full status without sinceRev (backwards compat)
                st1, h1, b1 = c.request("GET", "/?cmd=status&token=eo1", {"Accept-Encoding": "gzip"})
                self.assertEqual(st1, 200)
                j1 = json.loads(gzip.decompress(b1))
                self.assertIn("rev", j1)
                self.assertNotIn("unchanged", j1)
                self.assertEqual(len(j1["uploads"]), 15)
                self.assertIn("albums", j1)
                self.assertIn("albumsOn", j1)
                self.assertIn("hidden", j1)

                # Slim status with matching sinceRev
                st2, h2, b2 = c.request("GET", f"/?cmd=status&token=eo1&sinceRev={j1['rev']}", {"Accept-Encoding": "gzip"})
                self.assertEqual(st2, 200)
                j2 = json.loads(gzip.decompress(b2) if h2.get("content-encoding") == "gzip" else b2)
                self.assertTrue(j2.get("unchanged"))
                self.assertEqual(j2["rev"], j1["rev"])
                for bulky in ("uploads", "albums", "albumsOn", "hidden"):
                    self.assertNotIn(bulky, j2)
                self.assertLess(len(b2), len(b1))

                # Modify uploads index -> rev changes -> same sinceRev gets full payload again
                fx.all_entries.append({"id": "1700000099999", "title": "New Photo", "added": 1700000099})
                with open(os.path.join(fx.uploads, "index.json"), "w", encoding="utf-8") as f:
                    json.dump(fx.all_entries, f)
                st3, h3, b3 = c.request("GET", f"/?cmd=status&token=eo1&sinceRev={j1['rev']}", {"Accept-Encoding": "gzip"})
                self.assertEqual(st3, 200)
                j3 = json.loads(gzip.decompress(b3) if h3.get("content-encoding") == "gzip" else b3)
                self.assertNotIn("unchanged", j3)
                self.assertNotEqual(j3["rev"], j1["rev"])
                self.assertEqual(len(j3["uploads"]), 16)
            finally:
                c.close()

    def test_album_sheet_meta_and_binary_vs_base64_compat(self):
        with _AgentFixture(n_uploads=6, n_album_items=6) as fx:
            c = WireClient("127.0.0.1", fx.port)
            try:
                # 1. meta=1 omits base64 img, returns 16-hex key
                st_m, hm, bm = c.request("GET", "/?cmd=albumSheet&album=Travel&meta=1&token=eo1", {"Accept-Encoding": "gzip"})
                self.assertEqual(st_m, 200)
                jm = json.loads(gzip.decompress(bm) if hm.get("content-encoding") == "gzip" else bm)
                self.assertNotIn("img", jm)
                self.assertRegex(jm["key"], r"^[0-9a-f]{16}$")
                self.assertEqual(len(jm["items"]), 6)

                # 2. Fetch binary JPEG via albumSheetImg
                st_img, himg, bimg = c.request("GET", f"/?cmd=albumSheetImg&key={jm['key']}&token=eo1", {"Accept-Encoding": "gzip"})
                self.assertEqual(st_img, 200)
                self.assertEqual(himg.get("content-type"), "image/jpeg")
                self.assertNotIn("content-encoding", himg)
                self.assertEqual(himg.get("cache-control"), "private, max-age=86400, immutable")
                self.assertTrue(bimg.startswith(b"\xff\xd8"))
                # Revalidate -> 304
                st_304, _, _ = c.request("GET", f"/?cmd=albumSheetImg&key={jm['key']}&token=eo1", {"If-None-Match": himg["etag"]})
                self.assertEqual(st_304, 304)

                # 3. Default albumSheet (without meta=1) still returns base64 img matching binary
                st_b, hb, bb = c.request("GET", "/?cmd=albumSheet&album=Travel&token=eo1", {"Accept-Encoding": "gzip"})
                self.assertEqual(st_b, 200)
                jb = json.loads(gzip.decompress(bb) if hb.get("content-encoding") == "gzip" else bb)
                self.assertEqual(jb["key"], jm["key"])
                self.assertEqual(base64.b64decode(jb["img"]), bimg)

                # 4. Strict key validation on albumSheetImg
                st_bad, _, _ = c.request("GET", "/?cmd=albumSheetImg&key=../../etc/passwd&token=eo1")
                self.assertEqual(st_bad, 400)
                st_miss, _, _ = c.request("GET", "/?cmd=albumSheetImg&key=0000000000000000&token=eo1")
                self.assertEqual(st_miss, 404)
            finally:
                c.close()

    def test_immich_albums_gzip_and_cache(self):
        hits = []
        ae_seen = []

        class MockImmich(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                ae_seen.append(self.headers.get("Accept-Encoding", ""))
                data = [{"id": "11111111-1111-1111-1111-111111111111", "albumName": "Nature", "assetCount": 42}]
                if "shared=true" in self.path:
                    data = [{"id": "22222222-2222-2222-2222-222222222222", "albumName": "Family", "assetCount": 18}]
                raw = json.dumps(data).encode()
                gz = gzip.compress(raw)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockImmich)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            key = "A" * 32
            agent_mod._IMMICH_CACHE.clear()
            # fresh=True fetches both endpoints with Accept-Encoding: gzip
            res1 = agent_mod.immich_albums(url, key, fresh=True)
            self.assertEqual([a["name"] for a in res1], ["Family", "Nature"])
            self.assertEqual(len(hits), 2)
            self.assertTrue(all("gzip" in ae for ae in ae_seen))
            # fresh=False hits 60s cache (0 outbound requests)
            res2 = agent_mod.immich_albums(url, key, fresh=False)
            self.assertEqual(res2, res1)
            self.assertEqual(len(hits), 2)
            # fresh=True bypasses cache
            res3 = agent_mod.immich_albums(url, key, fresh=True)
            self.assertEqual(res3, res1)
            self.assertEqual(len(hits), 4)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_splash_gate_order_and_server_reachable_cache(self):
        # Gate before _splash_source()
        with mock.patch.object(agent_mod, "screen_is_on", return_value=False):
            self.assertFalse(agent_mod._splash_should_fetch(0.0, now_wanted=False, now=100.0))
            self.assertTrue(agent_mod._splash_should_fetch(100.0, now_wanted=True, now=120.0))
        with mock.patch.object(agent_mod, "screen_is_on", return_value=True):
            self.assertTrue(agent_mod._splash_should_fetch(0.0, now_wanted=False, now=100.0))
            self.assertFalse(agent_mod._splash_should_fetch(100.0, now_wanted=False, now=100.0 + 600.0))
            self.assertTrue(agent_mod._splash_should_fetch(100.0, now_wanted=False, now=100.0 + agent_mod.SPLASH_MIN_INTERVAL))

        # server_reachable 5s TTL cache
        health_hits = []

        class MockSrv(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                pass

            def do_GET(self):
                health_hits.append(("GET", self.path))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def do_POST(self):
                health_hits.append(("POST", self.path))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockSrv)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/frame"
            agent_mod._SRV_REACH_CACHE.update(url="", at=0.0, val=False)
            self.assertTrue(agent_mod.server_reachable(url))
            self.assertTrue(agent_mod.server_reachable(url))
            self.assertEqual(len(health_hits), 1)  # second call served from 5s TTL cache

            # cmd=next skips /healthz pre-flight and POSTs directly to /api/now/next
            health_hits.clear()
            replies = []
            h = agent_mod.H.__new__(agent_mod.H)
            h.reply = lambda code, text, extra=None, **kw: replies.append((code, text))
            with mock.patch.object(agent_mod, "native_player", return_value=None):
                h.run("next", {}, {"server": url, "source": "auto"})
            self.assertEqual(replies, [(200, "Next")])
            self.assertEqual(health_hits, [("POST", "/api/now/next")])
        finally:
            srv.shutdown()
            srv.server_close()

        # ensure_screen_at_start and clock_thread skip immediately when server is empty
        with mock.patch.object(agent_mod, "conf", return_value={"server": ""}), \
             mock.patch.object(agent_mod.os.path, "exists", return_value=False), \
             mock.patch.object(agent_mod, "screen") as m_screen, \
             mock.patch.object(agent_mod.time, "sleep") as m_sleep:
            agent_mod.ensure_screen_at_start()
            m_screen.assert_called_once_with(True)
            m_sleep.assert_not_called()
            agent_mod.clock_thread()
            m_sleep.assert_not_called()

    def test_control_html_client_optimizations_present(self):
        with open(os.path.join(SHARE_DIR, "control.html"), encoding="utf-8") as f:
            html = f.read()
        for needle in (
            "/fonts/preview/preview-Inter-Medium.ttf",
            "/fonts/preview/preview-Jost-Medium.ttf",
            "/fonts/preview/preview-Fraunces-Soft.ttf",
            "sinceRev",
            "meta: '1'",
            "albumSheetImg",
            "var(--sheet)",
            "VISUAL_CMDS",
            "syncUploadSelection",
            'id="liveqr" loading="lazy"',
            "eo1updchk",
            "0.92",
            "blob.size >= file.size",
            "(st.showing || {}).type === 'video'",
            "keysLoaded",
        ):
            self.assertIn(needle, html, msg=f"Missing {needle!r} in control.html")


class _BaselineHandler(BaseHTTPRequestHandler):
    """Simulates pre-optimization agent.py (HTTP/1.0, no gzip, no ETag/304, no-store, base64 sheet, full fonts, etc.)."""

    protocol_version = "HTTP/1.0"
    server_version = "eo1-agent"
    fixture = None

    def log_message(self, fmt, *a):
        pass

    def _reply(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        fx = self.fixture
        from urllib.parse import parse_qs, urlparse
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        cmd = q.get("cmd", "")
        if not cmd and u.path in ("/", "/control"):
            with open(os.path.join(SHARE_DIR, "control.html"), "rb") as f:
                return self._reply(200, "text/html; charset=utf-8", f.read())
        if u.path == "/manifest.webmanifest":
            with open(os.path.join(SHARE_DIR, "manifest.webmanifest"), "rb") as f:
                return self._reply(200, "application/manifest+json", f.read())
        if u.path == "/icon.svg":
            with open(os.path.join(SHARE_DIR, "icon.svg"), "rb") as f:
                return self._reply(200, "image/svg+xml", f.read())
        if u.path == "/icon.png":
            # Pre-quantization icon.png was 19,552 bytes
            return self._reply(200, "image/png", fx.baseline_icon_png)
        if u.path.startswith("/fonts/"):
            name = os.path.basename(u.path)
            with open(os.path.join(FONT_DIR, name), "rb") as f:
                return self._reply(200, "font/ttf", f.read())
        if cmd == "status":
            o = dict(fx.baseline_status, status="OK", statustext="status")
            return self._reply(200, "application/json", json.dumps(o).encode())
        if cmd == "sshKeys":
            return self._reply(200, "application/json", json.dumps({"keys": [], "sshOn": False, "status": "OK", "statustext": "Keys"}).encode())
        if cmd == "update":
            return self._reply(200, "application/json", json.dumps({"available": False, "current": "v1", "latest": "v1", "status": "OK", "statustext": "Up to date (v1)"}).encode())
        if cmd == "screenshot":
            w = int(q.get("w", "270"))
            return self._reply(200, "image/jpeg", fx.shot_1080_raw if w >= 600 else fx.shot_270_raw)
        if cmd == "uploadThumb":
            uid = q.get("id", "")
            with Image.open(os.path.join(fx.uploads, uid + ".jpg")) as im:
                im.thumbnail((240, 427))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=75)
            return self._reply(200, "image/jpeg", buf.getvalue())
        if cmd == "albumSheet":
            return self._reply(200, "application/json", fx.baseline_sheet_json)
        if cmd in ("setBrightness", "pin", "shuffle", "next", "rotate"):
            return self._reply(200, "application/json", json.dumps({"status": "OK", "statustext": cmd}).encode())
        return self._reply(200, "application/json", b'{"status": "OK", "statustext": "ok"}')


def run_benchmark(verbose=True):
    """Measure real raw loopback wire bytes for a realistic 10-minute control.html session:
    - Initial load (HTML + manifest + icon.svg + icon.png + setTime + status + shot + baseline sshKeys/update)
    - Display tab (3 font files)
    - Photos tab (30 uploads + 10 multi-select taps)
    - 40-item album contact sheet
    - 100 status polls (6s interval for 10 min)
    - 5 commands (3 non-visual: setBrightness, pin, shuffle; 2 visual: next, rotate)
    - 30s fullscreen preview on a still image
    """
    with _AgentFixture(n_uploads=30, n_album_items=40) as fx:
        # Prepare baseline fixtures (pre-quantization 19,552-byte icon, quality=68 non-progressive base64 albumSheet)
        fx.baseline_icon_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * (19552 - 8)

        # Capture full baseline status JSON from the real optimized server (uncompressed, without sinceRev)
        tmp_c = WireClient("127.0.0.1", fx.port)
        _, _, st_body = tmp_c.request("GET", "/?cmd=status&token=eo1")
        tmp_c.close()
        fx.baseline_status = json.loads(st_body)
        fx.baseline_status.pop("rev", None)

        # Build baseline quality=68 subsampling=0 non-progressive sheet (exact pre-opt encoder)
        cols, w, h = 4, 128, 224
        items = fx.all_entries[:40]
        rows = (len(items) + cols - 1) // cols
        sh_im = Image.new("RGB", (cols * w, rows * h), (20, 17, 15))
        from PIL import ImageOps
        for n, e in enumerate(items):
            with Image.open(os.path.join(fx.uploads, e["id"] + ".jpg")) as im:
                im = ImageOps.fit(im.convert("RGB"), (w, h))
                sh_im.paste(im, ((n % cols) * w, (n // cols) * h))
        sbuf = io.BytesIO()
        sh_im.save(sbuf, "JPEG", quality=68, subsampling=0)
        fx.baseline_sheet_json = json.dumps({
            "album": "Travel", "cols": cols, "w": w, "h": h,
            "items": [{"id": "local-up-" + e["id"], "title": e["title"]} for e in items],
            "img": base64.b64encode(sbuf.getvalue()).decode(),
            "status": "OK", "statustext": "Sheet",
        }).encode()

        # Start baseline server
        _BaselineHandler.fixture = fx
        base_srv = ThreadingHTTPServer(("127.0.0.1", 0), _BaselineHandler)
        base_port = base_srv.server_address[1]
        base_t = threading.Thread(target=base_srv.serve_forever, daemon=True)
        base_t.start()

        try:
            upload_ids = [e["id"] for e in fx.all_entries[:30]]
            cmds = [
                ("setBrightness", "value=180", False),
                ("pin", "value=toggle", False),
                ("shuffle", "value=on", False),
                ("next", "", True),
                ("rotate", "value=90", True),
            ]

            def measure_phase(client, fn):
                s0, r0, c0 = client.sent, client.recv, client.connections
                fn()
                return (client.sent - s0, client.recv - r0, client.connections - c0)

            # ---- BASELINE RUN (HTTP/1.0, no gzip, no cache, old control.html behavior) ----
            bc = WireClient("127.0.0.1", base_port, http_version="HTTP/1.0", keep_alive=False)
            b_phases = {}

            b_phases["1. Initial load (2nd visit)"] = measure_phase(bc, lambda: (
                bc.request("GET", "/"),
                bc.request("GET", "/manifest.webmanifest"),
                bc.request("GET", "/icon.svg"),
                bc.request("GET", "/icon.png"),
                bc.request("GET", "/?cmd=status&token=eo1"),
                bc.request("GET", "/?cmd=screenshot&w=270&q=70&token=eo1&t=1"),
                bc.request("GET", "/?cmd=sshKeys&token=eo1"),
                bc.request("GET", "/?cmd=update&value=check&token=eo1"),
            ))
            b_phases["2. Display tab (3 fonts)"] = measure_phase(bc, lambda: (
                bc.request("GET", "/fonts/Inter-Medium.ttf"),
                bc.request("GET", "/fonts/Jost-Medium.ttf"),
                bc.request("GET", "/fonts/Fraunces-Soft.ttf"),
            ))

            def b_photos():
                # Initial 30 thumbs + 10 select taps * 30 DOM-rebuilt thumbs (no-store => re-fetched each tap!)
                for _ in range(11):
                    for uid in upload_ids:
                        bc.request("GET", f"/?cmd=uploadThumb&id={uid}&token=eo1")

            b_phases["3. Photos (30 ups + 10 taps)"] = measure_phase(bc, b_photos)
            b_phases["4. 40-item album sheet"] = measure_phase(bc, lambda: bc.request("GET", "/?cmd=albumSheet&album=Travel&token=eo1"))
            b_phases["5. 100 status polls (10 min)"] = measure_phase(bc, lambda: [bc.request("GET", "/?cmd=status&token=eo1") for _ in range(100)])

            def b_cmds():
                for n, (name, qstr, _) in enumerate(cmds):
                    qs = f"&{qstr}" if qstr else ""
                    bc.request("GET", f"/?cmd={name}{qs}&token=eo1")
                    bc.request("GET", "/?cmd=status&token=eo1")
                    # Old cmd() ALWAYS passed forceShot=true
                    bc.request("GET", f"/?cmd=screenshot&w=270&q=70&token=eo1&t={10 + n}")

            b_phases["6. 5 commands"] = measure_phase(bc, b_cmds)
            b_phases["7. 30s fullscreen preview"] = measure_phase(bc, lambda: [
                bc.request("GET", f"/?cmd=screenshot&w=1080&q=85&token=eo1&t={100 + i}") for i in range(8)
            ])
            bc.close()

            # ---- OPTIMIZED RUN (HTTP/1.1 Keep-Alive, gzip, ETag/304, Cache-Control, new control.html) ----
            oc = WireClient("127.0.0.1", fx.port, http_version="HTTP/1.1", keep_alive=True)
            gz_h = {"Accept-Encoding": "gzip"}
            o_phases = {}
            rev_box = [""]

            # Cold browser cache for initial load: all static assets fetched once (gzipped + quantized icon.png);
            # sshKeys is lazy-loaded (not fetched on Play tab); checkUpdate runs once per 10-min session.
            def o_init():
                oc.request("GET", "/", gz_h)
                oc.request("GET", "/manifest.webmanifest", gz_h)
                oc.request("GET", "/icon.svg", gz_h)
                oc.request("GET", "/icon.png", gz_h)
                _, h_st, b_st = oc.request("GET", "/?cmd=status&token=eo1", gz_h)
                j_st = json.loads(gzip.decompress(b_st) if h_st.get("content-encoding") == "gzip" else b_st)
                rev_box[0] = j_st["rev"]
                oc.request("GET", "/?cmd=screenshot&w=270&q=70&token=eo1&t=1", gz_h)
                oc.request("GET", "/?cmd=update&value=check&token=eo1", gz_h)

            o_phases["1. Initial load (cold)"] = measure_phase(oc, o_init)
            o_phases["2. Display tab (3 preview fonts)"] = measure_phase(oc, lambda: (
                oc.request("GET", "/fonts/preview/preview-Inter-Medium.ttf", gz_h),
                oc.request("GET", "/fonts/preview/preview-Jost-Medium.ttf", gz_h),
                oc.request("GET", "/fonts/preview/preview-Fraunces-Soft.ttf", gz_h),
            ))

            def o_photos():
                # 30 thumbs fetched ONCE; 10 select taps toggle class in-place -> 0 additional HTTP requests!
                for uid in upload_ids:
                    oc.request("GET", f"/?cmd=uploadThumb&id={uid}&token=eo1", gz_h)

            o_phases["3. Photos (30 ups + 10 taps)"] = measure_phase(oc, o_photos)

            def o_sheet():
                _, hm, bm = oc.request("GET", "/?cmd=albumSheet&album=Travel&meta=1&token=eo1", gz_h)
                jm = json.loads(gzip.decompress(bm) if hm.get("content-encoding") == "gzip" else bm)
                oc.request("GET", f"/?cmd=albumSheetImg&key={jm['key']}&token=eo1", gz_h)

            o_phases["4. 40-item album sheet"] = measure_phase(oc, o_sheet)
            o_phases["5. 100 status polls (10 min)"] = measure_phase(oc, lambda: [
                oc.request("GET", f"/?cmd=status&token=eo1&sinceRev={rev_box[0]}", gz_h) for _ in range(100)
            ])

            def o_cmds():
                for n, (name, qstr, is_visual) in enumerate(cmds):
                    qs = f"&{qstr}" if qstr else ""
                    oc.request("GET", f"/?cmd={name}{qs}&token=eo1", gz_h)
                    oc.request("GET", f"/?cmd=status&token=eo1&sinceRev={rev_box[0]}", gz_h)
                    if is_visual:
                        oc.request("GET", f"/?cmd=screenshot&w=270&q=70&token=eo1&t={10 + n}", gz_h)

            o_phases["6. 5 commands"] = measure_phase(oc, o_cmds)
            o_phases["7. 30s fullscreen preview"] = measure_phase(oc, lambda: (
                # Still image: fetched ONCE on open (no 4s polling storm!)
                oc.request("GET", "/?cmd=screenshot&w=1080&q=85&token=eo1&t=100", gz_h),
            ))
            oc.close()

            b_sent = sum(v[0] for v in b_phases.values())
            b_recv = sum(v[1] for v in b_phases.values())
            b_tot = b_sent + b_recv
            b_conn = sum(v[2] for v in b_phases.values())

            o_sent = sum(v[0] for v in o_phases.values())
            o_recv = sum(v[1] for v in o_phases.values())
            o_tot = o_sent + o_recv
            o_conn = sum(v[2] for v in o_phases.values())

            pct_total = 100.0 * (b_tot - o_tot) / b_tot
            pct_sent = 100.0 * (b_sent - o_sent) / b_sent
            pct_recv = 100.0 * (b_recv - o_recv) / b_recv

            if verbose:
                print("\n=== 10-Minute Control Page Session Wire-Byte Benchmark (Real Loopback TCP) ===")
                print(f"{'Phase':<34} {'Baseline':>12} {'Optimized':>12} {'Reduction':>10}")
                print("-" * 72)
                for (bk, bv), (ok, ov) in zip(b_phases.items(), o_phases.items()):
                    bt, ot = bv[0] + bv[1], ov[0] + ov[1]
                    pr = 100.0 * (bt - ot) / bt if bt else 0.0
                    print(f"{ok:<34} {bt:>10,} B {ot:>10,} B {pr:>8.1f}%")
                print("-" * 72)
                print(f"{'Total Sent':<34} {b_sent:>10,} B {o_sent:>10,} B {pct_sent:>8.1f}%")
                print(f"{'Total Received':<34} {b_recv:>10,} B {o_recv:>10,} B {pct_recv:>8.1f}%")
                print(f"{'GRAND TOTAL (Sent + Received)':<34} {b_tot:>10,} B {o_tot:>10,} B {pct_total:>8.1f}%")
                print(f"{'TCP Connections Opened':<34} {b_conn:>12,} {o_conn:>12,} {100.0*(b_conn-o_conn)/b_conn:>8.1f}%")

            return {
                "baseline": {"sent": b_sent, "recv": b_recv, "total": b_tot, "conns": b_conn},
                "optimized": {"sent": o_sent, "recv": o_recv, "total": o_tot, "conns": o_conn},
                "reduction_pct": pct_total,
            }
        finally:
            base_srv.shutdown()
            base_srv.server_close()


class WireBenchmarkTest(unittest.TestCase):
    def test_10_minute_session_wire_reduction(self):
        res = run_benchmark(verbose=True)
        # Expect massive reduction (>75% total wire bytes and single Keep-Alive TCP connection)
        self.assertGreater(res["reduction_pct"], 75.0)
        self.assertEqual(res["optimized"]["conns"], 1)
        self.assertGreater(res["baseline"]["conns"], 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
