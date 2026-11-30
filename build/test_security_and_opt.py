#!/usr/bin/env python3
"""Offline tests for EO1bian security hardening, hardware optimizations, and boot/DTS helpers.

Run: python3 -I build/test_security_and_opt.py
"""
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from PIL import Image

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


gallery_sync = load_mod("eo1_gallery_sync_sec", os.path.join(EO1_LIB, "gallery-sync.py"))
wifi_mod = load_mod("eo1_wifi_sec", os.path.join(EO1_LIB, "wifi.py"))
pairing_mod = load_mod("eo1_pairing_sec", os.path.join(EO1_LIB, "pairing.py"))
ntfyremote = load_mod("eo1_ntfyremote_sec", os.path.join(EO1_LIB, "ntfyremote.py"))
ntfy_filter = load_mod("eo1_ntfy_filter_sec", os.path.join(REPO, "ntfy", "eo1-ntfy-filter.py"))
agent_mod = load_mod("eo1_agent_sec", os.path.join(EO1_LIB, "agent.py"))
player_layers = load_mod("eo1_player_layers_sec", os.path.join(EO1_LIB, "player-layers.py"))
eo1_dts = load_mod("eo1_dts_sec", os.path.join(REPO, "boot", "eo1-dts.py"))


class GallerySyncSecurityTests(unittest.TestCase):
    def test_safe_branch_rejects_git_options_and_traversal(self):
        self.assertEqual(gallery_sync.safe_branch("eo1"), "eo1")
        self.assertEqual(gallery_sync.safe_branch("release/v1.2"), "release/v1.2")
        self.assertEqual(gallery_sync.safe_branch(""), "eo1")
        for bad in ("--upload-pack=sh", "-flag", "a..b", "foo\nbar", "branch/", "branch."):
            with self.assertRaises(RuntimeError, msg=bad):
                gallery_sync.safe_branch(bad)

    def test_safe_store_path_containment(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(gallery_sync, "STORE", d):
            ok = gallery_sync.safe_store_path("img/photo.jpg")
            self.assertTrue(ok.startswith(os.path.realpath(d) + os.sep))
            for bad in ("../escape.jpg", "/etc/passwd", "img/../../etc/shadow", "", ".hidden", "img/a b.jpg"):
                with self.assertRaises(RuntimeError, msg=bad):
                    gallery_sync.safe_store_path(bad)

    def test_immich_safe_id_regex(self):
        self.assertIsNotNone(gallery_sync.SAFE_ID_RE.fullmatch("12345678-1234-1234-1234-1234567890ab"))
        self.assertIsNone(gallery_sync.SAFE_ID_RE.fullmatch("../../etc/passwd"))
        self.assertIsNone(gallery_sync.SAFE_ID_RE.fullmatch("id?extra=1"))

    def test_git_enospc_guard_skips_loop(self):
        with tempfile.TemporaryDirectory() as d:
            git_dir = os.path.join(d, "git")
            os.makedirs(os.path.join(git_dir, ".git"), exist_ok=True)
            flag = os.path.join(d, "enospc")
            free_now = os.statvfs(git_dir).f_bavail * os.statvfs(git_dir).f_frsize
            with open(flag, "w") as f:
                json.dump({"sha": "deadbeef1234567890", "free": free_now}, f)
            calls = []

            def fake_git(*args, check=True):
                calls.append(args)
                if args[:2] == ("config", "--get"):
                    return "git@github.com:owner/repo.git"
                if args[0] == "ls-remote":
                    return "deadbeef1234567890\trefs/heads/eo1\n"
                if args[0] == "rev-parse":
                    return "000000000000000000"
                raise AssertionError(f"unexpected git call: {args}")

            with mock.patch.object(gallery_sync, "GIT_ENOSPC", flag), \
                 mock.patch.object(gallery_sync, "GIT_STORE", git_dir):
                res = gallery_sync.git_update(fake_git, "git@github.com:owner/repo.git", "eo1")
                self.assertFalse(res)
                self.assertFalse(any(c[0] == "fetch" for c in calls))


class NtfyCryptoAndFilterTests(unittest.TestCase):
    def test_libcrypto_aes_ctr_matches_openssl_cli(self):
        key = bytes(range(32))
        iv = bytes(range(16, 32))
        for msg in (b"", b"a", b"hello EO1" * 100, bytes(range(256)) * 5):
            got = ntfyremote._ctr(key, iv, msg)
            exp = subprocess.run(
                ["openssl", "enc", "-aes-256-ctr", "-K", key.hex(), "-iv", iv.hex()],
                input=msg, capture_output=True, check=True,
            ).stdout
            self.assertEqual(got, exp)
            self.assertEqual(ntfyremote._ctr(key, iv, got), msg)
        self.assertTrue(ntfyremote._LIBCRYPTO, "expected in-process libcrypto to be active")

    def test_filter_rejects_bool_version_and_deep_nesting(self):
        self.assertFalse(ntfy_filter.eo1_message(json.dumps({
            "v": True, "iv": "A" * 22, "ct": "B" * 22, "mac": "C" * 43,
        }).encode()))
        deep = b"[" * 2000 + b"]" * 2000
        self.assertFalse(ntfy_filter.eo1_message(deep))

    def test_pair_writes_0600_config(self):
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, "live.json")
            with mock.patch.object(ntfyremote, "CONF", conf), \
                 mock.patch.object(ntfyremote, "restart"):
                ntfyremote.pair("https://ntfy.example.com", "tk_abcdefghij")
            mode = stat.S_IMODE(os.stat(conf).st_mode)
            self.assertEqual(mode, 0o600)


class WifiAndPairingSecurityTests(unittest.TestCase):
    def test_wifi_rejects_control_chars_and_long_utf8_ssid(self):
        ok, _ = wifi_mod.add("bad\nssid", "password123", connect=False)
        self.assertFalse(ok)
        ok, _ = wifi_mod.add("ok", "bad\rpassword", connect=False)
        self.assertFalse(ok)
        # 11 3-byte UTF-8 chars = 33 bytes (> 32 byte 802.11 limit)
        ok, _ = wifi_mod.add("\u2603" * 11, "password123", connect=False)
        self.assertFalse(ok)

    def test_wifi_scan_dedups_strongest_and_detects_security(self):
        sample = "\n".join([
            "bssid / frequency / signal level / flags / ssid",
            "aa:bb:cc:dd:ee:01\t2412\t-80\t[WPA2-PSK-CCMP][ESS]\tHomeNet",
            "aa:bb:cc:dd:ee:02\t2437\t-52\t[WPA2-PSK-CCMP][ESS]\tHomeNet",
            "aa:bb:cc:dd:ee:03\t2462\t-60\t[WPA2-SAE-CCMP][ESS]\tModernNet",
            "aa:bb:cc:dd:ee:04\t2412\t-70\t[WEP][ESS]\tOldNet",
            "aa:bb:cc:dd:ee:05\t2412\t-45\t[ESS]\t\\x00\\x00\\x00",
            "aa:bb:cc:dd:ee:06\t2412\t-65\t[ESS]\tOpenCafe",
        ])
        with mock.patch.object(wifi_mod, "wpa", side_effect=[(0, "OK", ""), (0, sample, "")]), \
             mock.patch.object(wifi_mod.time, "sleep"):
            nets = wifi_mod.scan()
        by_ssid = {n["ssid"]: n for n in nets}
        self.assertNotIn("\\x00\\x00\\x00", by_ssid)
        self.assertEqual(by_ssid["HomeNet"]["signal"], 96)  # (-52 + 100) * 2
        self.assertEqual(by_ssid["ModernNet"]["security"], "wpa")
        self.assertEqual(by_ssid["OldNet"]["security"], "wpa")
        self.assertEqual(by_ssid["OpenCafe"]["security"], "open")

    def test_pairing_sanitizes_hostname_and_ip(self):
        with mock.patch.object(pairing_mod.socket, "gethostname", return_value="bad;rm -rf /"):
            host, local, safe_ip = pairing_mod.addresses("192.168.1.10;id")
        self.assertEqual(host, "eo1")
        self.assertEqual(local, "eo1.local")
        self.assertEqual(safe_ip, "eo1.local")
        ps = pairing_mod.script("1234", "192.168.1.10", True)
        self.assertIn('(Get-Content "$k.pub" -Raw) + \'\'', ps)
        self.assertNotIn(";rm", ps)


class AgentAndPlayerOptimizationTests(unittest.TestCase):
    def test_agent_valid_branch(self):
        self.assertTrue(agent_mod.valid_branch("eo1"))
        self.assertTrue(agent_mod.valid_branch("main"))
        for bad in ("--upload-pack=x", "-bad", "a..b", "a/b/", "a//b", "a b", ""):
            self.assertFalse(agent_mod.valid_branch(bad), msg=bad)

    def test_splash_images_selective_want(self):
        buf = io.BytesIO()
        Image.new("RGB", (64, 128), (120, 80, 40)).save(buf, "JPEG")
        raw = buf.getvalue()
        subset = agent_mod.splash_images(raw, 270, want=("fb", "jpeg"))
        self.assertEqual(set(subset.keys()), {"fb", "jpeg"})
        full = agent_mod.splash_images(raw, 270)
        self.assertEqual(set(full.keys()), {"bmp", "fb", "jpeg", "rgba"})

    def test_evict_sheet_cache_keeps_newest(self):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for i in range(10):
                p = os.path.join(d, f"eo1-sheet-{i:02d}.jpg")
                with open(p, "wb") as f:
                    f.write(b"x")
                os.utime(p, (1000 + i, 1000 + i))
                paths.append(p)
            agent_mod._evict_sheet_cache(paths[-1], run_dir=d)
            left = sorted(os.listdir(d))
            self.assertEqual(len(left), agent_mod.SHEET_MAX_CACHE)
            self.assertEqual(left, [f"eo1-sheet-{i:02d}.jpg" for i in range(4, 10)])

    def test_player_caption_only_touches_bottom_band(self):
        font_path = os.path.join(REPO, "overlay", "usr", "share", "fonts", "truetype", "eo1bian", "Inter-Medium.ttf")
        im = Image.new("RGB", (1080, 1920), (30, 40, 50))
        out = player_layers.caption(im, "Test Artwork Title", font_path=font_path)
        self.assertEqual(out.size, (1080, 1920))
        self.assertEqual(out.getpixel((540, 100)), (30, 40, 50))
        # bottom band should be darkened by the gradient scrim
        self.assertLess(out.getpixel((540, 1910))[0], 30)

    def test_emmc_installable_requires_target_partition(self):
        with mock.patch.object(agent_mod.os.path, "exists", return_value=False):
            self.assertFalse(agent_mod.emmc_installable())
        with mock.patch.object(
            agent_mod.os.path,
            "exists",
            side_effect=lambda p: p == "/dev/disk/by-label/DATA",
        ):
            self.assertTrue(agent_mod.emmc_installable())
        with mock.patch.object(
            agent_mod.os.path,
            "exists",
            side_effect=lambda p: p == "/dev/disk/by-label/eo1emmc",
        ):
            self.assertTrue(agent_mod.emmc_installable())


class DeviceTreeSetStatusTests(unittest.TestCase):
    def test_set_status_does_not_overwrite_child_status(self):
        dts = (
            "/ {\n"
            "\tparent@1000 {\n"
            "\t\treg = <0x1000>;\n"
            "\t\tchild@0 {\n"
            '\t\t\tstatus = "okay";\n'
            "\t\t};\n"
            "\t};\n"
            "};\n"
        )
        a, b = eo1_dts.find_node(dts, r"parent@1000")
        out = eo1_dts.set_status(dts, a, b, "disabled")
        # Child's status must remain "okay", parent gets its own "disabled"
        pa, pb = eo1_dts.find_node(out, r"parent@1000")
        ca, cb = eo1_dts.find_node(out, r"child@0")
        self.assertIn('status = "okay";', out[ca:cb])
        parent_prefix = out[pa:ca]
        self.assertIn('status = "disabled";', parent_prefix)


class BuildConfigTests(unittest.TestCase):
    def test_packages_include_gstreamer_runtime_for_native_player(self):
        with open(os.path.join(REPO, "build", "packages.txt"), encoding="utf-8") as f:
            pkgs = {line.strip() for line in f if line.strip()}
        for required in (
            "lz4",
            "libgstreamer1.0-0",
            "libgstreamer-plugins-base1.0-0",
            "gstreamer1.0-plugins-base",
            "libgudev-1.0-0",
        ):
            self.assertIn(required, pkgs)

    def test_kernel_fragment_embeds_wl127x_nvs_and_rtc(self):
        with open(os.path.join(REPO, "build", "kernel-eo1.fragment"), encoding="utf-8") as f:
            frag = f.read()
        self.assertIn("ti-connectivity/wl127x-nvs.bin", frag)
        self.assertIn("CONFIG_RTC_DRV_M41T80=y", frag)
        self.assertIn("CONFIG_RD_LZ4=y", frag)

    def test_eo1_dts_supports_no_emmc_option(self):
        with open(os.path.join(REPO, "boot", "eo1-dts.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("EO1_DTS_NO_EMMC", src)
        self.assertIn(r'find_node(src, r"mmc@219c000")', src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
