#!/usr/bin/env python3
"""Offline test suite for #1-#4 feature pack:
  - Focal-point Fill cropping & warm gallery Paper mat (player-layers.py)
  - EXIF capture date auto-extraction, editable date & placard subtitle
  - Album rename & subset-safe manual photo reordering
  - Short H.264 MP4 video & Pixel Motion Photo upload + poster fallback
  - Evening warm tint (Night Shift: schedule + ambient lux auto + LUT tint)
  - Corner clock optional date & cached Open-Meteo local weather
  - Android PWA Web Share Target (/share + sw.js + manifest.webmanifest)
  - Mac CLI uploader (tools/eo1-send) multipart & backup helpers
  - Live Remote parity (ntfyremote.py: paper/fill edges, rotate, pin, transition, darkSleep, nightShift)
  - Streaming tar.gz Backup & validated safe Restore (including path traversal rejection)
"""
import gzip
import http.client
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(REPO, "overlay", "usr", "local", "lib", "eo1")
SHARE = os.path.join(REPO, "overlay", "usr", "share", "eo1")
sys.path.insert(0, LIB)


def _load_mod(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


agent = _load_mod("eo1_agent_feat", os.path.join(LIB, "agent.py"))
player_layers = _load_mod("eo1_player_layers_feat", os.path.join(LIB, "player-layers.py"))
ntfyremote = _load_mod("eo1_ntfyremote_feat", os.path.join(LIB, "ntfyremote.py"))


def _make_jpeg(size=(400, 200), color=(40, 120, 200), exif_date=None):
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    if exif_date:
        ex = im.getexif()
        ex[36867] = exif_date  # DateTimeOriginal
        im.save(buf, "JPEG", quality=92, exif=ex.tobytes())
    else:
        im.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def _make_fake_h264_mp4(width=1920, height=1080):
    """Minimal syntactically valid MP4 header with ftyp + avc1 visual sample entry dimensions."""
    ftyp = (20).to_bytes(4, "big") + b"ftypisom" + (0).to_bytes(4, "big") + b"isom"
    avc1_payload = b"\x00" * 24 + width.to_bytes(2, "big") + height.to_bytes(2, "big") + b"\x00" * 12
    avc1 = (8 + len(avc1_payload)).to_bytes(4, "big") + b"avc1" + avc1_payload
    return ftyp + avc1


class RenderingAndDisplayTests(unittest.TestCase):
    def test_focal_point_fill_crop_shifts_viewport(self):
        # Wide image: red left half, blue right half -> cropped into portrait 100x200
        im = Image.new("RGB", (400, 200), (220, 30, 30))
        im.paste(Image.new("RGB", (200, 200), (30, 60, 220)), (200, 0))
        left_crop = player_layers.fill(im, (100, 200), edges="fill", focal=(0.0, 0.5))
        right_crop = player_layers.fill(im, (100, 200), edges="fill", focal=(1.0, 0.5))
        self.assertEqual(left_crop.size, (100, 200))
        self.assertGreater(left_crop.getpixel((50, 100))[0], 180)
        self.assertGreater(right_crop.getpixel((50, 100))[2], 180)

    def test_paper_gallery_mat_renders_warm_archival_border(self):
        im = Image.new("RGB", (400, 300), (30, 90, 160))
        out = player_layers.fill(im, (540, 960), edges="paper")
        self.assertEqual(out.size, (540, 960))
        # Outer corners must be warm archival gallery paper (242, 237, 228)
        self.assertEqual(out.getpixel((5, 5)), (242, 237, 228))
        # Center must still be the artwork color
        c = out.getpixel((270, 480))
        self.assertGreater(c[2], 130)
        # resolve_edges allows paper
        self.assertEqual(player_layers.resolve_edges({"edges": "paper"}), "paper")
        self.assertEqual(player_layers.resolve_edges({"edges": "paper"}, {"fit": "cover"}), "fill")
        self.assertEqual(player_layers.resolve_edges({"edges": "paper"}, {"fit": "contain"}), "paper")

    def test_night_shift_schedule_auto_lux_and_warmth_lut(self):
        white = Image.new("RGB", (40, 40), (240, 240, 240))
        untouched = player_layers.apply_warmth(white, 0.0)
        self.assertEqual(untouched.getpixel((10, 10)), (240, 240, 240))
        warmed = player_layers.apply_warmth(white, 0.72)
        r, g, b = warmed.getpixel((10, 10))
        self.assertEqual(r, 240)
        self.assertLess(g, r)
        self.assertLess(b, g)

        # Schedule wrap-around (20:00 -> 07:00)
        ds_sched = {"nightShift": {"mode": "schedule", "strength": "candle", "start": "20:00", "end": "07:00"}}
        self.assertEqual(player_layers.night_shift_amount(ds_sched, now=time.struct_time((2026, 12, 28, 22, 30, 0, 0, 0, 0))), 1.0)
        self.assertEqual(player_layers.night_shift_amount(ds_sched, now=time.struct_time((2026, 12, 28, 14, 0, 0, 0, 0, 0))), 0.0)

        # Auto lux mode
        ds_auto = {"nightShift": {"mode": "auto", "strength": "warm", "lux": 40}}
        self.assertEqual(player_layers.night_shift_amount(ds_auto, lux=50.0), 0.0)
        self.assertEqual(player_layers.night_shift_amount(ds_auto, lux=5.0), 0.72)
        mid = player_layers.night_shift_amount(ds_auto, lux=25.0)
        self.assertTrue(0.0 < mid < 0.72)

    def test_draw_clock_with_date_and_weather(self):
        base = Image.new("RGB", (1080, 1920), (20, 20, 25))
        t = time.struct_time((2026, 12, 28, 21, 5, 0, 0, 362, 0))
        plain = player_layers.draw_clock(base, pos="top-right", fmt24=False, now=t)
        rich = player_layers.draw_clock(base, pos="top-right", fmt24=False, now=t, show_date=True, weather_text="54° Clear")
        self.assertEqual(rich.size, base.size)
        # Rich clock with second line should light up more bright pixels in top-right quadrant than plain clock
        p_bright = sum(1 for px in plain.crop((600, 0, 1080, 240)).getdata() if sum(px) > 300)
        r_bright = sum(1 for px in rich.crop((600, 0, 1080, 240)).getdata() if sum(px) > 300)
        self.assertGreater(r_bright, p_bright)


class AgentEndpointsAndBackupTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = self.td.name
        self.uploads = os.path.join(self.root, "uploads")
        os.makedirs(self.uploads, exist_ok=True)
        self.settings = os.path.join(self.root, "settings.json")
        self.hidden = os.path.join(self.root, "hidden.json")
        self.conf_path = os.path.join(self.root, "eo1.conf")
        self.wx_path = os.path.join(self.root, "eo1-weather.json")
        with open(self.conf_path, "w") as f:
            f.write("token=secret123\nrotate=90\n")
        root_statvfs = os.statvfs(self.root)

        self.patches = [
            mock.patch.object(agent, "UPLOADS", self.uploads),
            mock.patch.object(agent, "SETTINGS", self.settings),
            mock.patch.object(agent, "HIDDEN", self.hidden),
            mock.patch.object(agent, "CONF", self.conf_path),
            mock.patch.object(agent, "WEATHER_FILE", self.wx_path),
            mock.patch.object(agent, "PAGE_FILES", {
                "/manifest.webmanifest": (os.path.join(SHARE, "manifest.webmanifest"), "application/manifest+json"),
                "/sw.js": (os.path.join(SHARE, "sw.js"), "application/javascript; charset=utf-8"),
                "/icon.svg": (os.path.join(SHARE, "icon.svg"), "image/svg+xml"),
                "/icon.png": (os.path.join(SHARE, "icon.png"), "image/png"),
            }),
            mock.patch.object(agent, "player_local_cmd"),
            mock.patch.object(agent, "end_welcome"),
            mock.patch("os.path.ismount", return_value=True),
            mock.patch("os.statvfs", return_value=root_statvfs),
        ]
        for p in self.patches:
            p.start()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), agent.H)
        self.port = self.srv.server_address[1]
        self.thr = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thr.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.td.cleanup()

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        raw = r.read()
        hdrs = dict(r.getheaders())
        conn.close()
        return r.status, hdrs, raw

    def test_exif_date_motion_photo_video_focal_rename_reorder(self):
        # 1. JPEG with EXIF DateTimeOriginal auto-extracts 'Oct 2025'
        jpg = _make_jpeg(exif_date="2025:10:14 15:30:00")
        st, _, raw = self._req("POST", "/upload?token=secret123&name=autumn.jpg&album=Trips", body=jpg)
        self.assertEqual(st, 200, raw)
        u1 = json.loads(raw)["upload"]
        self.assertEqual(u1["date"], "Oct 2025")
        self.assertEqual(u1["album"], "Trips")

        # 2. Pixel Motion Photo (JPEG + appended 1920x1080 H.264 MP4) auto-extracts .mp4 + marks type='video'
        mp4 = _make_fake_h264_mp4(1920, 1080)
        motion = _make_jpeg() + mp4
        st, _, raw = self._req("POST", "/upload?token=secret123&name=PXL_20251015_MP.jpg&album=Trips", body=motion)
        self.assertEqual(st, 200, raw)
        u2 = json.loads(raw)["upload"]
        self.assertEqual(u2.get("type"), "video")
        self.assertTrue(os.path.exists(os.path.join(self.uploads, u2["id"] + ".mp4")))
        self.assertTrue(os.path.exists(os.path.join(self.uploads, u2["id"] + ".jpg")))

        # 3. Direct multipart video + poster upload
        eo1_send = _load_mod("eo1_send_cli", os.path.join(REPO, "tools", "eo1-send"))
        ctype, mbody = eo1_send.build_multipart(
            {},
            [("file", "clip.mp4", "video/mp4", mp4), ("poster", "poster.jpg", "image/jpeg", _make_jpeg())],
        )
        st, _, raw = self._req("POST", "/upload?token=secret123&name=clip.mp4&album=Trips", body=mbody,
                               headers={"Content-Type": ctype})
        self.assertEqual(st, 200, raw)
        u3 = json.loads(raw)["upload"]
        self.assertEqual(u3.get("type"), "video")

        # 4. Update focal point & date
        st, _, raw = self._req("GET", f"/?cmd=updateUpload&token=secret123&id={u1['id']}&fx=0.25&fy=0.35&date=Fall+2025")
        self.assertEqual(st, 200, raw)
        u1_upd = json.loads(raw)["upload"]
        self.assertEqual(u1_upd["focal"], [0.25, 0.35])
        self.assertEqual(u1_upd["date"], "Fall 2025")

        # 5. Reorder uploads
        order_json = json.dumps([u3["id"], u1["id"], u2["id"]])
        st, _, raw = self._req("POST", "/?token=secret123",
                               body=f"cmd=reorderUploads&order={order_json}".encode(),
                               headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(st, 200, raw)
        self.assertEqual([e["id"] for e in agent.uploads_index()], [u3["id"], u1["id"], u2["id"]])

        # 6. Rename album updates both uploads and active settings.albums
        agent.settings_set(albums=["Trips"])
        st, _, raw = self._req("GET", "/?cmd=renameAlbum&token=secret123&old=Trips&new=Canada+2025")
        self.assertEqual(st, 200, raw)
        self.assertEqual(json.loads(raw)["count"], 3)
        self.assertTrue(all(e.get("album") == "Canada 2025" for e in agent.uploads_index()))
        self.assertEqual(agent.load_settings().get("albums"), ["Canada 2025"])

        # 7. Deleting video upload removes both .jpg and .mp4
        st, _, _ = self._req("GET", f"/?cmd=deleteUpload&token=secret123&id={u2['id']}")
        self.assertEqual(st, 200)
        self.assertFalse(os.path.exists(os.path.join(self.uploads, u2["id"] + ".mp4")))
        self.assertFalse(os.path.exists(os.path.join(self.uploads, u2["id"] + ".jpg")))

    def test_android_share_target_and_sw_js(self):
        # /sw.js served with no-cache
        st, hdrs, raw = self._req("GET", "/sw.js")
        self.assertEqual(st, 200)
        self.assertIn("share", raw.decode())
        self.assertEqual(hdrs.get("Cache-Control"), "no-cache")

        # POST /share authenticated via SameSite cookie returns 303 -> /?shared=1
        eo1_send = _load_mod("eo1_send_cli2", os.path.join(REPO, "tools", "eo1-send"))
        ctype, body = eo1_send.build_multipart(
            {"album": "Shared Album", "title": "Pixel Shot"},
            [("media", "pxl.jpg", "image/jpeg", _make_jpeg(exif_date="2026:03:05 09:00:00"))],
        )
        # Without token -> 403
        st, _, _ = self._req("POST", "/share", body=body, headers={"Content-Type": ctype})
        self.assertEqual(st, 403)
        # With eo1_token cookie -> 303 redirect
        st, hdrs, _ = self._req("POST", "/share", body=body,
                                headers={"Content-Type": ctype, "Cookie": "eo1_token=secret123"})
        self.assertEqual(st, 303)
        self.assertEqual(hdrs.get("Location"), "/?shared=1")
        ups = agent.uploads_index()
        self.assertEqual(len(ups), 1)
        self.assertEqual(ups[0]["title"], "Pixel Shot")
        self.assertEqual(ups[0]["album"], "Shared Album")
        self.assertEqual(ups[0]["date"], "Mar 2026")

    def test_night_shift_weather_and_paper_edges_endpoints(self):
        st, _, raw = self._req("GET", "/?cmd=titles&token=secret123&edges=paper")
        self.assertEqual(st, 200, raw)
        self.assertEqual(agent.load_settings().get("edges"), "paper")

        st, _, raw = self._req("GET", "/?cmd=titles&token=secret123&clockDate=on")
        self.assertEqual(st, 200, raw)
        self.assertTrue(agent.load_settings().get("clockDate"))

        st, _, raw = self._req("GET", "/?cmd=nightShift&token=secret123&mode=schedule&strength=candle&start=21:00&end=06:30")
        self.assertEqual(st, 200, raw)
        ns = agent.load_settings()["nightShift"]
        self.assertEqual(ns["mode"], "schedule")
        self.assertEqual(ns["strength"], "candle")
        self.assertEqual(ns["start"], "21:00")

        # Mock Open-Meteo JSON response for weather & weatherSearch
        fake_forecast = {"current": {"temperature_2m": 53.6, "weather_code": 0}}
        fake_geo = {"results": [{"name": "Seattle", "admin1": "Washington", "country_code": "US", "latitude": 47.6062, "longitude": -122.3321}]}
        with mock.patch.object(agent, "_http_get_json", side_effect=[fake_geo, fake_forecast]):
            st, _, raw = self._req("GET", "/?cmd=weatherSearch&token=secret123&q=Seattle")
            self.assertEqual(st, 200, raw)
            self.assertEqual(json.loads(raw)["results"][0]["place"], "Seattle, Washington, US")

            st, _, raw = self._req("GET", "/?cmd=weather&token=secret123&enabled=on&place=Seattle&lat=47.6062&lon=-122.3321&unit=f")
            self.assertEqual(st, 200, raw)
            wx = json.loads(raw)["weather"]
            self.assertEqual(wx["current"]["text"], "54° Clear")

    def test_streaming_backup_and_validated_restore_roundtrip(self):
        agent.settings_set(edges="paper", rotate=0, clock="top-right", clockDate=True,
                           nightShift={"mode": "auto", "strength": "warm", "lux": 30})
        agent.hidden_save([{"id": "local-x1", "title": "Skip Me"}])
        jpg = _make_jpeg()
        st, _, raw = self._req("POST", "/upload?token=secret123&name=keep.jpg&album=Favs", body=jpg)
        self.assertEqual(st, 200)
        uid = json.loads(raw)["upload"]["id"]

        # Download full streaming backup over HTTP
        st, hdrs, tar_bytes = self._req("GET", "/?cmd=backup&photos=1&token=secret123")
        self.assertEqual(st, 200)
        self.assertIn("attachment; filename=", hdrs.get("Content-Disposition", ""))
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
            names = set(tf.getnames())
            self.assertIn("backup-meta.json", names)
            self.assertIn("settings.json", names)
            self.assertIn("hidden.json", names)
            self.assertIn("uploads/index.json", names)
            self.assertIn(f"uploads/{uid}.jpg", names)

        # Wipe current state, then restore via POST /restore
        os.unlink(self.settings)
        os.unlink(self.hidden)
        os.unlink(os.path.join(self.uploads, "index.json"))
        os.unlink(os.path.join(self.uploads, uid + ".jpg"))

        st, _, raw = self._req("POST", "/restore?token=secret123", body=tar_bytes)
        self.assertEqual(st, 200, raw)
        res = json.loads(raw)["restored"]
        self.assertTrue(res["settings"])
        self.assertTrue(res["hidden"])
        self.assertEqual(res["uploads"], 1)
        self.assertEqual(agent.load_settings()["edges"], "paper")
        self.assertEqual(agent.hidden_list()[0]["id"], "local-x1")
        self.assertTrue(os.path.isfile(os.path.join(self.uploads, uid + ".jpg")))

        # Security: path traversal tar must be rejected with 400 and leave settings untouched
        evil_buf = io.BytesIO()
        with tarfile.open(fileobj=evil_buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("../evil.txt")
            ti.size = 4
            tf.addfile(ti, io.BytesIO(b"nope"))
        st, _, raw = self._req("POST", "/restore?token=secret123", body=evil_buf.getvalue())
        self.assertEqual(st, 400)


class LiveRemoteParityTests(unittest.TestCase):
    def test_new_live_remote_commands(self):
        calls = []

        def fake_api(cmd, **kw):
            calls.append((cmd, kw))
            return "ok"

        for cmd_obj, expected in [
            ({"c": "edges", "v": "fill"}, ("titles", {"edges": "fill"})),
            ({"c": "edges", "v": "paper"}, ("titles", {"edges": "paper"})),
            ({"c": "rotate", "v": 0}, ("rotate", {"value": "0"})),
            ({"c": "pin", "v": True}, ("pin", {"value": "on"})),
            ({"c": "transition", "v": 1.5}, ("transition", {"value": "1.5"})),
            ({"c": "darkSleep", "v": True}, ("darkSleep", {"enabled": "on"})),
            ({"c": "nightShift", "v": "auto"}, ("nightShift", {"mode": "auto"})),
        ]:
            calls.clear()
            res = ntfyremote.run_command(fake_api, cmd_obj)
            self.assertEqual(res, "ok")
            self.assertEqual(calls, [expected])

        # Invalid values rejected without calling API
        calls.clear()
        self.assertIn("rotate:", ntfyremote.run_command(fake_api, {"c": "rotate", "v": 45}))
        self.assertIn("edges:", ntfyremote.run_command(fake_api, {"c": "edges", "v": "neon"}))
        self.assertIn("nightShift:", ntfyremote.run_command(fake_api, {"c": "nightShift", "v": "invalid"}))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
