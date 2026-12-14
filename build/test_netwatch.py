"""Simulated runs of eo1-netwatch, the EO1's Wi-Fi watch: the real script with a fake clock, router, phone,
systemctl and eo1-setup-ap. A router that is off for the night (repairs, a reboot; after it NetworkManager, the
setup Wi-Fi and back to the saved network by itself), a router that ignores ping, a phone on the setup Wi-Fi,
a short outage, an EO1 with nothing saved, a network saved on the setup page right at boot
and a phone that stays on the setup Wi-Fi.
  python -I debian/build/test_netwatch.py        (needs sh: Git Bash on Windows; ~2 min there)"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "overlay", "usr", "local", "bin", "eo1-netwatch")
SH = shutil.which("sh") or next((p for p in (r"C:\Program Files\Git\usr\bin\sh.exe", r"C:\Program Files\Git\bin\sh.exe")
                                 if os.path.exists(p)), None)

STUBS = {
    # the fake clock: /proc/uptime is a file; sleep moves it on and ends the run at END
    "sleep": r'''t=$(now); s=${1%%.*}; [ -n "$s" ] || s=0
echo "$((t + s)).00 0.00" > "$W/uptime"
# the setup page saves a network at SAVE_AT: the profile is there and eo1-setup-ap try has left the access point
if [ "$SAVE_AT" -gt 0 ] && [ $((t + s)) -ge "$SAVE_AT" ] && [ ! -e "$W/saved" ]; then
  : > "$W/saved"; printf '[wifi]\nssid=Home\n' > "$W/stick/state/wifi.nmconnection"
  rm -f "$W/run/eo1-setup-ap.json"; echo "t=$SAVE_AT setup page saved a network" >> "$W/events.log"
fi
if [ $((t + s)) -ge "$END" ]; then kill -TERM $PPID 2>/dev/null; fi''',
    "ip": r'''case "$1" in
route) [ -e "$W/run/eo1-setup-ap.json" ] || echo "default via 192.168.1.1 dev wlan0 proto dhcp metric 10" ;;
neigh) if [ "$(router_on)" = 1 ] && [ ! -e "$W/run/eo1-setup-ap.json" ]; then
         echo "192.168.1.1 dev wlan0 lladdr xx:xx:xx:xx:xx:xx REACHABLE"; else echo "192.168.1.1 dev wlan0 FAILED"; fi ;;
esac''',
    "ping": r'''if [ "$(router_on)" = 1 ] && [ "$PING_BLOCKED" != 1 ] && [ ! -e "$W/run/eo1-setup-ap.json" ]; then exit 0; fi
adv 3; exit 1''',
    "curl": "exit 7",
    "iw": r'''[ -e "$W/run/eo1-setup-ap.json" ] && [ "$(phone_on)" = 1 ] && printf 'Station xx:xx:xx:xx:xx:xx (on wlan0)\n\tinactive time:\t80 ms\n'
exit 0''',
    "systemctl": r'''log "systemctl $*"''',
    # what the real eo1-setup-ap does to the state files; a retry takes ~8 s when the router is there, ~20 s if not
    "eo1-setup-ap": r'''log "setup-ap $*"
mkdir -p "$W/run/eo1-ap"      # its lock folder: the setup Wi-Fi has run this boot
case "$1" in
start) echo '{"ssid": "EO1-setup-EEFF"}' > "$W/run/eo1-setup-ap.json"; rm -f "$W/run/eo1-nm-on" ;;
retry) [ -e "$W/run/eo1-setup-ap.json" ] || exit 2
       rm -f "$W/run/eo1-nm-on"
       if [ "$(router_on)" = 1 ]; then adv 8; rm -f "$W/run/eo1-setup-ap.json"; log "retry ok"; exit 0; fi
       adv 20; log "retry failed"; exit 1 ;;
esac''',
    "eo1-stick-write": r'''exec "$@"''',
}
WORLD = r'''now() { cut -d. -f1 "$W/uptime"; }
adv() { echo "$(($(now) + $1)).00 0.00" > "$W/uptime"; }
log() { echo "t=$(now) $*" >> "$W/events.log"; }
router_on() { t=$(now); if [ "$t" -ge "$OFF_FROM" ] && [ "$t" -lt "$OFF_UNTIL" ]; then echo 0; else echo 1; fi; }
phone_on() { t=$(now); if [ "$t" -ge "$PHONE_FROM" ] && [ "$t" -lt "$PHONE_UNTIL" ]; then echo 1; else echo 0; fi; }
'''


def run(start, end, off=(0, 0), phone=(0, 0), ping_blocked=False, saved=True, save_at=0):
    """Runs eo1-netwatch from uptime start to end. Returns [(t, event)] and the lines of logs/netwatch.txt."""
    t = tempfile.mkdtemp()
    w = t.replace("\\", "/")
    for d in ("bin", "run", "stick/state", "stick/logs", "sys/class/net/wlan0"):
        os.makedirs(os.path.join(t, d))
    if saved:
        with open(os.path.join(t, "stick", "state", "wifi.nmconnection"), "w", newline="\n") as f:
            f.write("[wifi]\nssid=Home\n")
    with open(os.path.join(t, "uptime"), "w", newline="\n") as f:
        f.write("%d.00 0.00\n" % start)
    with open(os.path.join(t, "world.sh"), "w", newline="\n") as f:
        f.write(WORLD + "END=%d\nOFF_FROM=%d\nOFF_UNTIL=%d\nPHONE_FROM=%d\nPHONE_UNTIL=%d\nPING_BLOCKED=%d\nSAVE_AT=%d\n"
                % ((end,) + off + phone + (int(ping_blocked), save_at)))
    for name, body in STUBS.items():
        p = os.path.join(t, "bin", name)
        with open(p, "w", newline="\n") as f:
            f.write('#!/bin/sh\n. "$W/world.sh"\n' + body + "\n")
        os.chmod(p, 0o755)
    src = open(SCRIPT, encoding="utf-8").read()
    for a, b in (("/media/eo1usb", w + "/stick"), ("/run/", w + "/run/"), ("/etc/eo1/eo1.conf", w + "/eo1.conf"),
                 ("/proc/uptime", w + "/uptime"), ("/sys/class/net/wlan0", w + "/sys/class/net/wlan0")):
        src = src.replace(a, b)
    with open(os.path.join(t, "netwatch.sh"), "w", newline="\n") as f:
        f.write(src)
    env = dict(os.environ, W=w)
    # PATH for sh: the stubs first, then sh's own tools (cut, awk, sed, grep, seq, date)
    env["PATH"] = os.pathsep.join([os.path.join(t, "bin"), os.path.dirname(SH), env.get("PATH", "")])
    subprocess.run([SH, "-c", 'PATH="$W/bin:$PATH"; exec sh "$W/netwatch.sh"'], env=env, timeout=900,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ev = []
    if os.path.exists(os.path.join(t, "events.log")):
        for line in open(os.path.join(t, "events.log"), encoding="utf-8"):
            mt = re.match(r"t=(\d+) (.*)", line.strip())
            if mt:
                ev.append((int(mt.group(1)), mt.group(2)))
    notes = []
    if os.path.exists(os.path.join(t, "stick", "logs", "netwatch.txt")):
        notes = [ln.strip() for ln in open(os.path.join(t, "stick", "logs", "netwatch.txt"), encoding="utf-8")]
    shutil.rmtree(t, ignore_errors=True)
    return ev, notes


def times(ev, what):
    return [t for t, e in ev if e.startswith(what)]


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok or not detail else "   (%s)" % (detail,)))
    if not ok:
        check.failed = True


check.failed = False
if not SH:
    sys.exit("no sh found (Git Bash on Windows)")
H = 3600

# 1. up for 7 h, the router goes off for the night at 7 h 10 min: 3 repairs, then one reboot
ev, notes = run(start=7 * H, end=9 * H, off=(7 * H + 600, 30 * H))
rep, reb = times(ev, "systemctl restart wpa_supplicant@wlan0"), times(ev, "systemctl reboot")
check("night, up 7 h: 3 repairs before the reboot", len(rep) == 3 and reb and all(r < reb[0] for r in rep), ev)
check("night, up 7 h: reboot ~12-14 min after the router went off", reb and 600 + 11 * 60 <= reb[0] - 7 * H <= 600 + 15 * 60, reb)
check("night, up 7 h: no setup Wi-Fi before the reboot", not times(ev, "setup-ap"))

# 2. the boot after it, router still off for 30 min: NetworkManager, the setup Wi-Fi, then back by itself
ev, notes = run(start=0, end=75 * 60, off=(0, 30 * 60))
nm, ap = times(ev, "systemctl start NetworkManager"), times(ev, "setup-ap start")
tries, ok = times(ev, "setup-ap retry"), times(ev, "retry ok")
check("router off at boot: NetworkManager after ~100 s", nm and 100 <= nm[0] <= 120, nm)
check("router off at boot: setup Wi-Fi ~5 min later", ap and 390 <= ap[0] <= 440, ap)
check("setup Wi-Fi: tries the saved network about every 5-6 min", len(tries) >= 3 and all(
    280 <= b - a <= 420 for a, b in zip(tries, tries[1:])), tries)
check("setup Wi-Fi: back on the saved network within ~6.5 min of the router", ok and 30 * 60 <= ok[0] <= 30 * 60 + 390, ok)
check("setup Wi-Fi: no more tries once back", ok and not [t for t in tries if t > ok[0]], tries)
check("setup Wi-Fi: watched again afterwards, no repairs needed", ok and not [
    t for t in times(ev, "systemctl restart") if t > ok[0]])
check("setup Wi-Fi: logged once", sum("saved Wi-Fi works again" in n for n in notes) == 1, notes)

# 3. a router that ignores ping (but answers ARP): no NetworkManager, no repairs, no setup Wi-Fi
ev, notes = run(start=0, end=H, ping_blocked=True)
check("router ignores ping: no NetworkManager hand-over", not times(ev, "systemctl start NetworkManager"), ev)
check("router ignores ping: no repairs, no setup Wi-Fi",
      not times(ev, "systemctl restart") and not times(ev, "setup-ap"), ev)

# 4. a phone on the setup Wi-Fi: no tries while it is there, the first one 5 min after it left
ev, notes = run(start=0, end=45 * 60, off=(0, 99 * H), phone=(450, 1500))
tries = times(ev, "setup-ap retry")
check("phone on the setup Wi-Fi: no tries while it is there", not [t for t in tries if t < 1500], tries)
check("phone on the setup Wi-Fi: tries again ~5 min after it left", tries and 1500 + 180 <= tries[0] <= 1500 + 420, tries)

# 5. a short outage (10 min, up 1 h): repairs at most, no reboot, no setup Wi-Fi
ev, notes = run(start=H, end=H + 40 * 60, off=(H + 120, H + 720))
check("short outage: no reboot, no setup Wi-Fi", not times(ev, "systemctl reboot") and not times(ev, "setup-ap"), ev)

# 6. nothing saved: the setup Wi-Fi at once and no tries (there is nothing to go back to)
ev, notes = run(start=0, end=30 * 60, saved=False)
check("nothing saved: setup Wi-Fi at once", times(ev, "setup-ap start")[:1] == [0], ev)
check("nothing saved: no tries", not times(ev, "setup-ap retry"), ev)

# 7. first setup: the network is saved on the setup page ~85 s after boot and is still joining at 100 s: no
#    NetworkManager hand-over (it would not know that network before the next boot), eo1-setup-ap try goes on
ev, notes = run(start=0, end=20 * 60, saved=False, save_at=85, off=(0, 110))
check("first setup, saved at 85 s: no NetworkManager hand-over", not times(ev, "systemctl start NetworkManager"), ev)
check("first setup, saved at 85 s: no repairs, no second setup Wi-Fi",
      not times(ev, "systemctl restart") and times(ev, "setup-ap start") == [0], ev)

# 8. a phone that stays on the setup Wi-Fi (it knows the code): a try at least every 30 min anyway
ev, notes = run(start=0, end=80 * 60, off=(0, 40 * 60), phone=(450, 99 * H))
ap, tries, ok = times(ev, "setup-ap start"), times(ev, "setup-ap retry"), times(ev, "retry ok")
check("phone stays on: the first try ~30 min after the setup Wi-Fi started", ap and tries and
      1800 <= tries[0] - ap[0] <= 1800 + 150, (ap, tries))
check("phone stays on: then every ~30 min", len(tries) >= 2 and all(1800 <= b - a <= 1800 + 90
                                                                     for a, b in zip(tries, tries[1:])), tries)
check("phone stays on: back on the saved network after the router returned", ok and 40 * 60 <= ok[0] <= 40 * 60 + 1920, ok)

sys.exit(1 if check.failed else 0)
