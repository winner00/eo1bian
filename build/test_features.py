#!/usr/bin/env python3
"""Offline tests for EO1bian fork OTA guard, upload UX/albums/fit, pin/pause, transitions,
museum placard + corner clock overlays, and APDS9300 dark-room auto-sleep.
"""
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_mod(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


agent_mod = load_mod("agent_feat", os.path.join(REPO, "overlay", "usr", "local", "lib", "eo1", "agent.py"))
player_mod = load_mod("player_feat", os.path.join(REPO, "overlay", "usr", "local", "lib", "eo1", "player-layers.py"))
update_mod = load_mod("update_feat", os.path.join(REPO, "overlay", "usr", "local", "bin", "eo1-update"))


class OtaSafeguardTests(unittest.TestCase):
    def test_update_repo_defaults_to_fork(self):
        with open(os.path.join(REPO, "overlay", "usr", "share", "eo1", "update-repo"), encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), "winner00/eo1bian")

    def test_update_channel_off_disables_checks(self):
        with mock.patch.object(update_mod, "channel", return_value="off"):
            st = update_mod.check()
        self.assertFalse(st["available"])
        self.assertEqual(st["latest"], "")
        self.assertIn("disabled", st["notes"].lower())

    def test_update_http_404_is_graceful(self):
        err = urllib.error.HTTPError("https://api.github.com/repos/winner00/eo1bian/releases/latest", 404, "Not Found", {}, None)
        with mock.patch.object(update_mod, "channel", return_value="winner00/eo1bian"), \
             mock.patch.object(update_mod.urllib.request, "urlopen", side_effect=err):
            st = update_mod.check()
        self.assertFalse(st["available"])
        self.assertIn("winner00/eo1bian", st["notes"])

    def test_no_emmc_active_reads_dt_status(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "status")
            with open(p, "wb") as f:
                f.write(b"disabled\x00")
            with mock.patch.object(update_mod, "EMMC_DT_STATUS", p):
                self.assertTrue(update_mod.no_emmc_active())
            with open(p, "wb") as f:
                f.write(b"okay\x00")
            with mock.patch.object(update_mod, "EMMC_DT_STATUS", p):
                self.assertFalse(update_mod.no_emmc_active())


class UploadAndAlbumTests(unittest.TestCase):
    def test_save_upload_preserves_landscape_sharpness_and_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            ups = os.path.join(d, "uploads")
            buf = io.BytesIO()
            Image.new("RGB", (4000, 3000), (80, 120, 160)).save(buf, "JPEG")
            raw = buf.getvalue()
            fake_vfs = mock.Mock(f_bavail=50000, f_frsize=4096)
            with mock.patch.object(agent_mod, "UPLOADS", ups), \
                 mock.patch.object(agent_mod.os.path, "ismount", return_value=True), \
                 mock.patch.object(agent_mod.os, "statvfs", return_value=fake_vfs):
                entry = agent_mod.save_upload(raw, "moab_sunset.jpg", album="Travel", artist="Tylar 2026", fit="cover")
                self.assertEqual(entry["title"], "moab sunset")
                self.assertEqual(entry["album"], "Travel")
                self.assertEqual(entry["artist"], "Tylar 2026")
                self.assertEqual(entry["fit"], "cover")
                with Image.open(os.path.join(ups, entry["id"] + ".jpg")) as saved:
                    self.assertEqual(saved.size, (2560, 1920))

                # albums_info picks up custom upload album as phone-sourced
                with mock.patch.object(agent_mod, "HIDDEN", os.path.join(d, "hidden.json")), \
                     mock.patch.object(agent_mod, "SETTINGS", os.path.join(d, "settings.json")):
                    info = agent_mod.albums_info()
                    albs = {a["key"]: a for a in info["albums"]}
                    self.assertIn("Travel", albs)
                    self.assertEqual(albs["Travel"]["source"], "phone")
                    self.assertEqual(albs["Travel"]["count"], 1)

    def test_bulk_uploads_move_fit_and_delete(self):
        with tempfile.TemporaryDirectory() as d:
            ups = os.path.join(d, "uploads")
            os.makedirs(ups)
            idx = [
                {"id": "1001", "title": "A", "added": 1},
                {"id": "1002", "title": "B", "added": 2},
                {"id": "1003", "title": "C", "album": "Old", "added": 3},
            ]
            for e in idx:
                with open(os.path.join(ups, e["id"] + ".jpg"), "wb") as f:
                    f.write(b"jpg")
            with open(os.path.join(ups, "index.json"), "w", encoding="utf-8") as f:
                json.dump(idx, f)
            with mock.patch.object(agent_mod, "UPLOADS", ups):
                self.assertEqual(agent_mod.bulk_uploads(["1001", "1002", "bad"], "move", album="Landscapes"), 2)
                after_move = {e["id"]: e for e in agent_mod.uploads_index()}
                self.assertEqual(after_move["1001"]["album"], "Landscapes")
                self.assertEqual(after_move["1002"]["album"], "Landscapes")
                self.assertEqual(after_move["1003"]["album"], "Old")

                self.assertEqual(agent_mod.bulk_uploads(["1003"], "move", album=""), 1)
                self.assertNotIn("album", {e["id"]: e for e in agent_mod.uploads_index()}["1003"])

                self.assertEqual(agent_mod.bulk_uploads(["1001", "1003"], "fit", fit="cover"), 2)
                after_fit = {e["id"]: e for e in agent_mod.uploads_index()}
                self.assertEqual(after_fit["1001"]["fit"], "cover")
                self.assertEqual(after_fit["1003"]["fit"], "cover")

                self.assertEqual(agent_mod.bulk_uploads(["1002"], "delete"), 1)
                self.assertFalse(os.path.exists(os.path.join(ups, "1002.jpg")))
                self.assertEqual([e["id"] for e in agent_mod.uploads_index()], ["1001", "1003"])

    def test_album_sheet_mcu_aligned_and_landscape(self):
        import base64
        import io
        with tempfile.TemporaryDirectory() as d:
            ups = os.path.join(d, "uploads")
            os.makedirs(ups)
            colors = [(220, 20, 20), (20, 220, 20), (20, 20, 220), (220, 220, 20), (220, 20, 220)]
            idx = []
            for n, rgb in enumerate(colors, 1):
                iid = str(2000 + n)
                Image.new("RGB", (400, 300), rgb).save(os.path.join(ups, iid + ".jpg"), "JPEG", quality=95)
                idx.append({"id": iid, "title": "P%d" % n, "album": "Mix", "added": n})
            with open(os.path.join(ups, "index.json"), "w", encoding="utf-8") as f:
                json.dump(idx, f)
            with mock.patch.object(agent_mod, "UPLOADS", ups), \
                 mock.patch.object(agent_mod, "SHEET_DIR", d):
                port = agent_mod.album_sheet("Mix", landscape=False)
                self.assertEqual((port["cols"], port["w"], port["h"]), (4, 128, 224))
                self.assertEqual(port["w"] % 16, 0)
                self.assertEqual(port["h"] % 16, 0)
                pim = Image.open(io.BytesIO(base64.b64decode(port["img"])))
                self.assertEqual(pim.size, (4 * 128, 2 * 224))
                # Edge pixels inside cell 0 (red) and cell 1 (green) must not bleed across the seam
                self.assertGreater(pim.getpixel((127, 100))[0], 180)
                self.assertLess(pim.getpixel((127, 100))[1], 60)
                self.assertGreater(pim.getpixel((128, 100))[1], 180)
                self.assertLess(pim.getpixel((128, 100))[0], 60)

                land = agent_mod.album_sheet("Mix", landscape=True)
                self.assertEqual((land["cols"], land["w"], land["h"]), (3, 224, 128))
                lim = Image.open(io.BytesIO(base64.b64decode(land["img"])))
                self.assertEqual(lim.size, (3 * 224, 2 * 128))

    def test_update_upload_clears_blank_album_and_artist(self):
        with tempfile.TemporaryDirectory() as d:
            ups = os.path.join(d, "uploads")
            os.makedirs(ups)
            idx = [{"id": "3001", "title": "Moraine Lake", "album": "Canada", "artist": "Test", "added": 1}]
            with open(os.path.join(ups, "index.json"), "w", encoding="utf-8") as f:
                json.dump(idx, f)
            replies = []
            h = agent_mod.H.__new__(agent_mod.H)
            h.path = "/?cmd=updateUpload&token=eo1&id=3001&title=Moraine+Lake&artist=&album=&fit=cover"
            h.reply = lambda code, text, extra=None, **kw: replies.append((code, text, extra))
            with mock.patch.object(agent_mod, "UPLOADS", ups), \
                 mock.patch.object(agent_mod, "conf", return_value={"token": "eo1"}), \
                 mock.patch.object(agent_mod, "player_local_cmd"), \
                 mock.patch.object(agent_mod, "end_welcome"):
                h.handle_cmd({})
            self.assertEqual(replies[0][0], 200)
            with open(os.path.join(ups, "index.json"), encoding="utf-8") as f:
                saved = json.load(f)
            self.assertNotIn("album", saved[0])
            self.assertNotIn("artist", saved[0])
            self.assertEqual(saved[0]["fit"], "cover")


class PlayerDisplayAndSlideshowTests(unittest.TestCase):
    def test_fill_cover_crops_landscape_to_portrait_full_bleed(self):
        im = Image.new("RGB", (2000, 1000), (200, 50, 50))
        out = player_mod.fill(im, (1080, 1920), edges="fill")
        self.assertEqual(out.size, (1080, 1920))
        # top and bottom pixels should be red image content, not black/blurred bars
        self.assertGreater(out.getpixel((540, 10))[0], 180)
        self.assertGreater(out.getpixel((540, 1910))[0], 180)

    def test_resolve_edges_per_item_override(self):
        self.assertEqual(player_mod.resolve_edges({"edges": "blur"}, {"id": "a", "fit": "cover"}), "fill")
        self.assertEqual(player_mod.resolve_edges({"edges": "fill"}, {"id": "a", "fit": "contain"}), "blur")
        self.assertEqual(player_mod.resolve_edges({"edges": "mat"}, {"id": "a", "fit": "contain"}), "mat")
        self.assertEqual(
            player_mod.resolve_edges({"edges": "blur", "itemFit": {"local-1": "cover"}}, {"id": "local-1"}),
            "fill",
        )

    def test_placard_and_clock_render_cleanly(self):
        font_path = os.path.join(REPO, "overlay", "usr", "share", "fonts", "truetype", "eo1bian", "Inter-Medium.ttf")
        im = Image.new("RGB", (1080, 1920), (220, 220, 220))
        p = player_mod.placard(im, "Starry Night Over the Rhone", "Vincent van Gogh · 1888", font_path=font_path)
        self.assertEqual(p.size, (1080, 1920))
        # Lower-left placard should darken the light background, top-left untouched
        self.assertEqual(p.getpixel((60, 60)), (220, 220, 220))
        self.assertLess(p.getpixel((90, 1830))[0], 120)

        t = time.struct_time((2026, 11, 30, 14, 5, 0, 0, 334, 0))
        c1 = player_mod.draw_clock(im, pos="top-right", fmt24=False, font_path=font_path, now=t)
        c2 = player_mod.draw_clock(im, pos="bottom-right", fmt24=True, font_path=font_path, now=t)
        self.assertEqual(c1.size, (1080, 1920))
        self.assertEqual(c2.size, (1080, 1920))
        self.assertNotEqual(c1.tobytes(), im.tobytes())
        self.assertNotEqual(c2.tobytes(), im.tobytes())

    def test_gallery_pin_and_custom_transition(self):
        with tempfile.TemporaryDirectory() as d:
            ups = os.path.join(d, "uploads")
            os.makedirs(ups)
            idx = [
                {"id": "1", "title": "First", "album": "Art", "artist": "A1", "fit": "cover", "added": 1},
                {"id": "2", "title": "Second", "album": "Art", "added": 2},
            ]
            with open(os.path.join(ups, "index.json"), "w", encoding="utf-8") as f:
                json.dump(idx, f)
            settings_path = os.path.join(d, "settings.json")
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump({"interval": 10, "shuffle": False, "pinned": True, "transition": 0.8}, f)
            with mock.patch.object(player_mod, "GALLERY_ROOT", d), \
                 mock.patch.object(player_mod, "UPLOADS", ups), \
                 mock.patch.object(player_mod, "SETTINGS", settings_path), \
                 mock.patch.object(player_mod, "HIDDEN", os.path.join(d, "hidden.json")), \
                 mock.patch.object(player_mod, "PLAYER_CMD", os.path.join(d, "cmd")):
                g = player_mod.Gallery()
                st1 = g.state()
                self.assertEqual(st1["item"]["id"], "local-up-1")
                self.assertEqual(st1["item"]["artist"], "A1")
                self.assertEqual(st1["item"]["fit"], "cover")
                self.assertAlmostEqual(st1["transition"], 0.8)
                # Even well past interval (10s), pinned holds item 1
                g.started -= 120
                st2 = g.state()
                self.assertEqual(st2["item"]["id"], "local-up-1")
                # Unpinning resets started cleanly and later advances
                with open(settings_path, "w", encoding="utf-8") as f:
                    json.dump({"interval": 10, "shuffle": False, "pinned": False, "transition": 0}, f)
                st3 = g.state()
                self.assertEqual(st3["item"]["id"], "local-up-1")
                self.assertEqual(st3["transition"], 0.0)
                g.started -= 15
                st4 = g.state()
                self.assertEqual(st4["item"]["id"], "local-up-2")


class DarkSleepStateMachineTests(unittest.TestCase):
    def test_debounce_hysteresis_and_manual_respect(self):
        cfg = {"enabled": True, "lux": 2.0, "delay": 60}
        state = {"dark_since": None, "bright_since": None, "snooze_until": 0.0}
        # Brief darkness (< 60 s) does not sleep
        self.assertIsNone(agent_mod.dark_sleep_step(1.0, 100.0, True, False, False, False, cfg, state))
        self.assertIsNone(agent_mod.dark_sleep_step(1.5, 150.0, True, False, False, False, cfg, state))
        # Momentary light resets timer
        self.assertIsNone(agent_mod.dark_sleep_step(5.0, 155.0, True, False, False, False, cfg, state))
        self.assertIsNone(state["dark_since"])
        # Continuous darkness >= 60 s triggers sleep
        self.assertIsNone(agent_mod.dark_sleep_step(0.5, 200.0, True, False, False, False, cfg, state))
        self.assertEqual(agent_mod.dark_sleep_step(0.5, 260.0, True, False, False, False, cfg, state), "sleep")

        # While sleeping: lux=3.0 is below wake hysteresis (max(2*2, 2+2) = 4.0) -> stays asleep
        self.assertIsNone(agent_mod.dark_sleep_step(3.0, 300.0, False, True, False, False, cfg, state))
        self.assertIsNone(agent_mod.dark_sleep_step(3.0, 320.0, False, True, False, False, cfg, state))
        # Lux >= 4.0 for 10 s wakes
        self.assertIsNone(agent_mod.dark_sleep_step(6.0, 330.0, False, True, False, False, cfg, state))
        self.assertEqual(agent_mod.dark_sleep_step(6.0, 340.0, False, True, False, False, cfg, state), "wake")

        # Never wakes if manual_off or sched_off is active
        self.assertIsNone(agent_mod.dark_sleep_step(20.0, 400.0, False, True, True, False, cfg, state))
        self.assertIsNone(agent_mod.dark_sleep_step(20.0, 420.0, False, True, True, False, cfg, state))
        self.assertIsNone(agent_mod.dark_sleep_step(20.0, 450.0, False, True, False, True, cfg, state))
        self.assertIsNone(agent_mod.dark_sleep_step(20.0, 470.0, False, True, False, True, cfg, state))

        # Snooze prevents immediate re-sleep after manual screen-on in a dim room
        state["snooze_until"] = 600.0
        self.assertIsNone(agent_mod.dark_sleep_step(0.0, 500.0, True, False, False, False, cfg, state))
        self.assertIsNone(agent_mod.dark_sleep_step(0.0, 599.0, True, False, False, False, cfg, state))

        # Disabling darkSleep while dark-sleeping wakes the screen
        self.assertEqual(
            agent_mod.dark_sleep_step(0.0, 700.0, False, True, False, False, {"enabled": False}, state),
            "wake",
        )


class OrientationTests(unittest.TestCase):
    def test_effective_rotate_prefers_settings_over_conf(self):
        with mock.patch.object(agent_mod, "load_settings", return_value={"rotate": 0}):
            self.assertEqual(agent_mod.effective_rotate({"rotate": "90"}), 0)
        with mock.patch.object(agent_mod, "load_settings", return_value={"rotate": 180}):
            self.assertEqual(agent_mod.effective_rotate({"rotate": "90"}), 180)
        with mock.patch.object(agent_mod, "load_settings", return_value={}):
            self.assertEqual(agent_mod.effective_rotate({"rotate": "270"}), 270)

    def test_panel_to_panel_always_outputs_raw_1920x1080_in_all_orientations(self):
        font_path = os.path.join(REPO, "overlay", "usr", "share", "fonts", "truetype", "eo1bian", "Inter-Medium.ttf")
        im = Image.new("RGB", (1600, 900), (90, 130, 170))
        panel = player_mod.Panel(90)
        for rot, expected_view in ((0, (1920, 1080)), (180, (1920, 1080)), (90, (1080, 1920)), (270, (1080, 1920))):
            with mock.patch.object(player_mod, "display_settings", return_value={"rotate": rot}):
                self.assertEqual(panel.view_size(), expected_view)
                raw = panel.to_panel(
                    im,
                    title="Landscape Mountain",
                    font=font_path,
                    edges="fill",
                    subtitle="Utah · 2026",
                    title_style="placard",
                    clock="top-right",
                    clock24h=False,
                    clock_font=font_path,
                )
                self.assertEqual(raw.size, (1920, 1080))

    def test_landscape_card_and_welcome_render_1920x1080(self):
        c = player_mod.card(
            "Set up this EO1",
            ["!First turn off mobile data"],
            [
                ("WIFI:T:WPA;S:EO1;P:1234;;", "Wi-Fi", ["1. Join Wi-Fi"]),
                ("http://10.42.0.1:2324/#token=abc", "Control", ["2. Open page"]),
            ],
            view=(1920, 1080),
        )
        self.assertEqual(c.size, (1920, 1080))
        with mock.patch.object(player_mod, "LOGO", os.path.join(REPO, "overlay", "usr", "share", "eo1", "eo1bian-main.png")):
            w = player_mod.welcome("192.168.1.50", view=(1920, 1080))
            self.assertEqual(w.size, (1920, 1080))

    def test_qr_overlay_timeout_30s_and_dismiss(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "done.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"at": 12345.0, "url": "http://192.168.1.50:2324/", "title": "Control this EO1"}, f)
            player_mod._done_seen.clear()
            real_open = open
            def fake_open(path, *a, **kw):
                if path == "/run/eo1-setup-done.json":
                    return real_open(p, *a, **kw)
                if path in ("/run/eo1-install.json", "/run/eo1-setup-ap.json"):
                    raise FileNotFoundError(path)
                return real_open(path, *a, **kw)
            with mock.patch("builtins.open", side_effect=fake_open), \
                 mock.patch.object(player_mod.time, "monotonic", return_value=100.0):
                msg = player_mod.setup_message()
                self.assertIsNotNone(msg)
                self.assertTrue(msg[0].startswith("done|"))
            # After 30 seconds -> auto-dismisses
            with mock.patch("builtins.open", side_effect=fake_open), \
                 mock.patch.object(player_mod.time, "monotonic", return_value=130.5):
                self.assertIsNone(player_mod.setup_message())
            # When dismissed=True before 30s -> dismisses immediately
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"at": 12345.0, "url": "http://192.168.1.50:2324/", "title": "Control this EO1", "dismissed": True}, f)
            with mock.patch("builtins.open", side_effect=fake_open), \
                 mock.patch.object(player_mod.time, "monotonic", return_value=105.0):
                self.assertIsNone(player_mod.setup_message())


if __name__ == "__main__":
    unittest.main(verbosity=2)
