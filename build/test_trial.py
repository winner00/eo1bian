"""Simulated trial boots: the real eo1-trial (keeps an update, or restores the old boot files and restarts) with a
fake clock, router and player. Kept when the router answers ping or only ARP (a router that ignores ping) and a
picture is on screen; restored when there is no network or no picture; nothing done without a pending trial.
  python -I debian/build/test_trial.py        (needs sh: Git Bash on Windows)"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "overlay", "usr", "local", "bin", "eo1-trial")
SH = shutil.which("sh") or next((p for p in (r"C:\Program Files\Git\usr\bin\sh.exe", r"C:\Program Files\Git\bin\sh.exe")
                                 if os.path.exists(p)), None)

STUBS = {
    "sleep": r'''t=$(now); s=${1%%.*}; [ -n "$s" ] || s=0
echo "$((t + s))" > "$W/clock"
if [ $((t + s)) -ge 1200 ]; then kill -TERM $PPID 2>/dev/null; fi''',
    "ip": r'''case "$1" in
route) [ "$NET" = none ] || echo "default via 192.168.1.1 dev wlan0 proto dhcp metric 10" ;;
neigh) if [ "$NET" = ping ] || [ "$NET" = arp ]; then echo "192.168.1.1 dev wlan0 lladdr xx:xx:xx:xx:xx:xx REACHABLE"
       else echo "192.168.1.1 dev wlan0 FAILED"; fi ;;
esac''',
    "ping": r'''[ "$NET" = ping ] && exit 0
echo "$(($(now) + 3))" > "$W/clock"; exit 1''',
    "curl": "exit 7",
    "systemctl": r'''log "systemctl $*"; exit 0''',
    "eo1-stick-write": r'''exec "$@"''',
    "eo1-boot-write": r'''log "boot-write $*"''',
}
WORLD = r'''now() { cat "$W/clock"; }
log() { echo "t=$(now) $*" >> "$W/events.log"; }
'''


def run(net, picture=True, pending=True):
    """One trial boot. net: ping (answers ping), arp (ignores ping, answers ARP) or none."""
    t = tempfile.mkdtemp()
    w = t.replace("\\", "/")
    for d in ("bin", "run", "stick/trial", "stick/logs"):
        os.makedirs(os.path.join(t, d))
    if pending:
        with open(os.path.join(t, "stick", "trial", "pending"), "w", newline="\n") as f:
            f.write("patches/10-eo1.tar.gz\n")
    open(os.path.join(t, "run", "eo1-player-native"), "w").close()
    with open(os.path.join(t, "run", "eo1-player.json"), "w", newline="\n") as f:
        f.write('{"showing": {"id": "a"}}' if picture else '{}')
    with open(os.path.join(t, "clock"), "w", newline="\n") as f:
        f.write("0\n")
    with open(os.path.join(t, "world.sh"), "w", newline="\n") as f:
        f.write(WORLD + "NET=%s\n" % net)
    for name, body in STUBS.items():
        p = os.path.join(t, "bin", name)
        with open(p, "w", newline="\n") as f:
            f.write('#!/bin/sh\n. "$W/world.sh"\n' + body + "\n")
        os.chmod(p, 0o755)
    src = open(SCRIPT, encoding="utf-8").read()
    for a, b in (("/media/eo1usb", w + "/stick"), ("/run/", w + "/run/"), ("/etc/eo1/eo1.conf", w + "/eo1.conf")):
        src = src.replace(a, b)
    with open(os.path.join(t, "trial.sh"), "w", newline="\n") as f:
        f.write(src)
    env = dict(os.environ, W=w)
    env["PATH"] = os.pathsep.join([os.path.join(t, "bin"), os.path.dirname(SH), env.get("PATH", "")])
    subprocess.run([SH, "-c", 'PATH="$W/bin:$PATH"; exec sh "$W/trial.sh"'], env=env, timeout=300,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ev = []
    if os.path.exists(os.path.join(t, "events.log")):
        for line in open(os.path.join(t, "events.log"), encoding="utf-8"):
            m = re.match(r"t=(\d+) (.*)", line.strip())
            if m:
                ev.append((int(m.group(1)), m.group(2)))
    log = open(os.path.join(t, "stick", "logs", "trial.txt"), encoding="utf-8").read() \
        if os.path.exists(os.path.join(t, "stick", "logs", "trial.txt")) else ""
    still = os.path.exists(os.path.join(t, "stick", "trial", "pending"))
    end = int(open(os.path.join(t, "clock")).read().strip())
    shutil.rmtree(t, ignore_errors=True)
    return ev, log, still, end


failed = False


def check(name, ok, detail=""):
    global failed
    print(("ok   " if ok else "FAIL ") + name + ("" if ok or not detail else "   (%s)" % (detail,)))
    failed = failed or not ok


if not SH:
    sys.exit("no sh found (Git Bash on Windows)")

ev, log, still, end = run("ping")
check("router answers ping: kept after 2-3 min", "accepted" in log and not still and 120 <= end <= 180, (log, end))
check("router answers ping: nothing restored, no restart", not [e for t, e in ev if "boot-write" in e or "reboot" in e], ev)

ev, log, still, end = run("arp")
check("router ignores ping but answers ARP: kept", "accepted" in log and not still, (log, end))
check("router ignores ping: nothing restored, no restart", not [e for t, e in ev if "boot-write" in e or "reboot" in e], ev)

ev, log, still, end = run("none")
check("no network: the old boot files back and one restart", "FAILED" in log and not still and
      [e for t, e in ev if e == "boot-write --restore patches/10-eo1.tar.gz"] and
      [e for t, e in ev if e == "systemctl reboot"], (log, ev))
check("no network: gives up after 3-5 min", 180 <= end <= 300, end)

ev, log, still, end = run("ping", picture=False)
check("no picture on screen: the old boot files back", "FAILED" in log and
      [e for t, e in ev if e.startswith("boot-write --restore")], (log, ev))

ev, log, still, end = run("ping", pending=False)
check("no trial pending: nothing done", not ev and not log and end == 0, (ev, log, end))

sys.exit(1 if failed else 0)
