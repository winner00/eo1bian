"""Offline tests for the setup Wi-Fi (eo1-setup-ap) with a fake clock, wpa_supplicant and router: start and stop in
both network modes, the retry of the saved network that eo1-netwatch runs (router back, still off, found but not
joining), and try after the setup page.
  python -I debian/build/test_setupap.py"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "overlay", "usr", "local", "bin", "eo1-setup-ap")

world = {}


def now():
    return world["clock"]


def wpa_now():
    """wpa_supplicant@wlan0's state for the scenario, counted from its last (re)start."""
    if world["wpa_started"] is None:
        return ""
    e = now() - world["wpa_started"]
    sc = world["scenario"]
    if sc == "found":
        return "SCANNING" if e < 4 else "ASSOCIATING" if e < 6 else "COMPLETED"
    if sc == "wrongpw":
        return "ASSOCIATING" if int(e) % 4 < 2 else "DISCONNECTED"
    return "SCANNING"


def wpa(*args, timeout=10):
    world["card_kept"] &= os.path.exists(m.STATE)    # the setup card stays on the screen while trying
    if args and args[0] == "status":
        return 0, "bssid=xx:xx:xx:xx:xx:xx\nwpa_state=%s\n" % wpa_now(), ""
    return 0, "", ""


def status():
    world["card_kept"] &= os.path.exists(m.STATE)
    ok = wpa_now() == "COMPLETED"
    return {"connected": ok, "ssid": "Home" if ok else None, "signal": 70 if ok else None,
            "ip": "192.168.1.50" if ok else None}


fake = types.ModuleType("wifi")
fake.wpa = wpa
fake.status = status
fake.scan = lambda: [{"ssid": "Home", "signal": 80, "security": "wpa"}]
sys.modules["wifi"] = fake

loader = importlib.machinery.SourceFileLoader("eo1_setup_ap", SCRIPT)
spec = importlib.util.spec_from_loader("eo1_setup_ap", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)


class Clock:
    @staticmethod
    def sleep(s):
        world["clock"] += s

    @staticmethod
    def time():
        return 1.7e9 + world["clock"]


def sh(*cmd, timeout=20):
    c = list(cmd)
    world["calls"].append(c)
    if c[0] == "systemctl" and "wpa_supplicant@wlan0.service" in c:
        world["wpa_started"] = now() if c[1] in ("start", "restart") else None
    if c[0] == "/sbin/wpa_supplicant":
        world["ap"] = True
    return 0


def kill(pid, sig):
    if sig == signal.SIGTERM:
        world["ap"] = False


def poke():
    world["pokes"] += 1


m.time = Clock
m.sh = sh
m.ap_pid = lambda: 4242 if world["ap"] else None
m.poke_player = poke
m.mac = lambda: "aabbccddeeff"
m.iw_scan = lambda: []
os.kill = kill

TMP = tempfile.mkdtemp()
m.DIR = os.path.join(TMP, "eo1-ap")
m.STATE = os.path.join(TMP, "eo1-setup-ap.json")
m.DONE = os.path.join(TMP, "eo1-setup-done.json")
m.NETFILE = os.path.join(TMP, "network", "05-eo1-setup-ap.network")
m.NM_ON = os.path.join(TMP, "eo1-nm-on")
WAS_NM = os.path.join(m.DIR, "was-nm")


def fresh(nm=False, scenario="absent"):
    for p in (m.DIR, os.path.dirname(m.NETFILE)):
        shutil.rmtree(p, ignore_errors=True)
    for p in (m.STATE, m.DONE, m.NM_ON):
        if os.path.exists(p):
            os.unlink(p)
    world.update(clock=0.0, calls=[], wpa_started=None if nm else 0.0, ap=False, pokes=0, scenario=scenario,
                 card_kept=True)
    if nm:
        open(m.NM_ON, "w").close()


def at(cmd):
    """Index of the first call equal to cmd, or -1."""
    return next((i for i, c in enumerate(world["calls"]) if c == cmd), -1)


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        check.failed = True


check.failed = False
NETWORKD_START = ["systemctl", "start", "systemd-networkd.service"]
NM_START = ["systemctl", "start", "NetworkManager.service"]

# --- start in the default mode (wpa_supplicant@wlan0 + networkd)
fresh()
m.start("")
st = json.load(open(m.STATE))
check("start: network name from the MAC", st["ssid"] == "EO1-setup-EEFF")
check("start: an 8-digit code", len(st["code"]) == 8 and st["code"].isdigit())
check("start: the access point runs", world["ap"])
check("start: networkd runs for the addresses", at(NETWORKD_START) >= 0)
check("start: NetworkManager's wpa_supplicant is stopped too",
      any(c[:2] == ["systemctl", "stop"] and "wpa_supplicant.service" in c for c in world["calls"]))
check("start: the default mode stays", not os.path.exists(WAS_NM) and not os.path.exists(m.NM_ON))

# --- start from NetworkManager mode (eo1-netwatch's fallback): networkd could not run there before
fresh(nm=True)
m.start("Could not join Home")
check("start from NetworkManager mode: that mode is left (networkd may run)", not os.path.exists(m.NM_ON))
check("start from NetworkManager mode: remembered for stop", os.path.exists(WAS_NM))
check("start from NetworkManager mode: networkd started after the access point", at(NETWORKD_START) > at(
    [c for c in world["calls"] if c[0] == "/sbin/wpa_supplicant"][0]))
world["calls"] = []
m.stop()
check("stop: back to NetworkManager mode", os.path.exists(m.NM_ON) and not os.path.exists(WAS_NM))
check("stop: networkd stopped before NetworkManager starts",
      0 <= at(["systemctl", "stop", "systemd-networkd.service"]) < at(NM_START))
check("stop: setup state gone and the screen told", not os.path.exists(m.STATE) and world["pokes"] >= 1)
check("stop: the access point is gone", not world["ap"])

# --- retry while the router is back
fresh(nm=True)
m.start("Could not join Home")
st0 = json.load(open(m.STATE))
world.update(calls=[], pokes=0, clock=1000.0, scenario="found")
rc = m.retry()
check("retry, router back: connected (exit 0)", rc == 0)
check("retry, router back: in ~10 s", world["clock"] - 1000 <= 12)
check("retry, router back: setup state gone, the screen told", not os.path.exists(m.STATE) and world["pokes"] == 1)
check("retry, router back: the setup card stayed until connected", world["card_kept"])
check("retry, router back: no new access point", not world["ap"] and not any(
    c[0] == "/sbin/wpa_supplicant" for c in world["calls"]))
check("retry: wpa_supplicant@wlan0 from now on, NetworkManager mode dropped",
      not os.path.exists(m.NM_ON) and not os.path.exists(WAS_NM) and world["wpa_started"] is not None)

# --- retry while the router is still off
fresh()
m.start("Could not join Home")
st0 = json.load(open(m.STATE))
world.update(calls=[], pokes=0, clock=1000.0, scenario="absent")
rc = m.retry()
st1 = json.load(open(m.STATE))
check("retry, router off: not connected (exit 1)", rc == 1)
check("retry, router off: gave up within ~20 s", 14 <= world["clock"] - 1000 <= 22)
check("retry, router off: the access point is back", world["ap"])
check("retry, router off: same name, code, message and start time", st1 == st0)
check("retry, router off: the setup card stayed", world["card_kept"])

# --- retry with the network there but not joining (password changed on the router)
fresh()
m.start("Could not join Home")
world.update(calls=[], clock=1000.0, scenario="wrongpw")
rc = m.retry()
check("retry, network found but not joining: exit 1 after the full 40 s", rc == 1 and 39 <= world["clock"] - 1000 <= 46)
check("retry, network found but not joining: the access point is back", world["ap"] and os.path.exists(m.STATE))

# --- retry with no setup Wi-Fi running
fresh()
rc = m.retry()
check("retry without the setup Wi-Fi: nothing touched (exit 2)", rc == 2 and world["calls"] == [])

# --- the setup page saves a network while in NetworkManager mode
fresh(nm=True)
m.start("Could not join Home")
world.update(calls=[], clock=0.0, scenario="found")
m.try_network("Home")
check("try from NetworkManager mode: connected, the address card is shown", os.path.exists(m.DONE))
check("try from NetworkManager mode: wpa_supplicant@wlan0 afterwards",
      not os.path.exists(m.NM_ON) and not os.path.exists(WAS_NM))

# --- try with a wrong password: the access point comes back with a message
fresh()
m.start("")
code0 = json.load(open(m.STATE))["code"]
world.update(calls=[], clock=0.0, scenario="wrongpw")
m.try_network("Home")
st = json.load(open(m.STATE))
check("try, wrong password: setup Wi-Fi back with the reason", world["ap"] and "Could not join Home" in st["message"])
check("try, wrong password: the same code, so the phone joins again by itself", st["code"] == code0)

shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if check.failed else 0)
