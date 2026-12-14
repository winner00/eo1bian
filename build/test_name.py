"""Tests for renaming an EO1 from the control page (agent.py: clean_name, eo1txt_with and the setName command).
  python -I debian/build/test_name.py        the name rules and the eo1.txt edit (anywhere)
With EO1_TEST_AGENT=1, as root in a Linux container, it also runs the real agent and renames through its HTTP
API: eo1.txt on a mounted boot partition, /etc/hostname, the hostname itself and the agent's replies. Needs
Debian's flock (util-linux; busybox's has no -w), so a bookworm image with python3 added, e.g. eo1-nametest:
  MSYS_NO_PATHCONV=1 docker run --rm --network none --cap-add SYS_ADMIN -v "$(pwd -W)/debian:/src:ro" \\
    -v "<empty folder>:/media/eo1usb" eo1-nametest sh -c 'mkdir -p /usr/local/lib/eo1 /etc/eo1 &&
    cp /src/overlay/usr/local/lib/eo1/*.py /usr/local/lib/eo1/ && cp /src/overlay/usr/local/bin/eo1-stick-write
    /usr/local/bin/ && echo rw > /run/eo1-mode && echo token=t3st > /etc/eo1/eo1.conf &&
    EO1_TEST_AGENT=1 python3 -I /src/build/test_name.py'"""
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
LIB = os.path.join(HERE, "..", "overlay", "usr", "local", "lib", "eo1")
sys.path.insert(0, LIB)
spec = importlib.util.spec_from_file_location("agent", os.path.join(LIB, "agent.py"))
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)
failed = False


def check(name, ok, detail=""):
    global failed
    print(("ok   " if ok else "FAIL ") + name + ("" if ok or not detail else "   (%s)" % (detail,)))
    failed = failed or not ok


def get(data, key):
    """What eo1-config's get() reads from eo1.txt: CR dropped, first KEY= line, spaces around = ignored."""
    for line in data.decode("utf-8", "replace").replace("\r", "").split("\n"):
        m = re.match(r"\s*%s\s*=\s*(.*)" % re.escape(key), line)
        if m:
            return m.group(1)
    return None


# ---- the name rules: what can be typed on a phone, as a hostname
cn = agent.clean_name
check("Hall -> hall", cn("Hall") == "hall")
check("Living room -> living-room", cn("Living room") == "living-room")
check("Kök -> kok, ÅÄÖ åäö -> aao-aao", cn("Kök") == "kok" and cn("ÅÄÖ åäö") == "aao-aao")
check("  EO1_Hall!! -> eo1-hall", cn("  EO1_Hall!! ") == "eo1-hall")
check("dots are not part of a name: eo1.kitchen -> eo1-kitchen", cn("eo1.kitchen") == "eo1-kitchen")
check("nothing usable -> empty", cn("") == "" and cn("---") == "" and cn("\U0001F600") == "" and cn(None) == "")
check("at most 63 characters", cn("a" * 70) == "a" * 63)
long_dash = cn("ab-" * 30)
check("cut at 63 never ends on -", len(long_dash) <= 63 and not long_dash.endswith("-"))
check("only a-z, 0-9 and - inside, never - at the ends",
      all(re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?", cn(s)) for s in ("Hall", "x--y", "-a-", "Ä b_c.d")))

# ---- the eo1.txt edit: one line changes, the rest stays byte for byte
tpl = open(os.path.join(HERE, "..", "stick", "eo1.txt"), "rb").read()
crlf = tpl.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
w = agent.eo1txt_with
out = w(tpl, "hostname", "hall")
check("template: hostname=eo1 becomes hostname=hall", b"\nhostname=hall\n" in out and get(out, "hostname") == "hall")
check("template: nothing else changes", out.replace(b"hostname=hall", b"hostname=eo1") == tpl)
out = w(crlf, "hostname", "hall")
check("CRLF (Notepad): the line keeps CRLF", b"\r\nhostname=hall\r\n" in out and get(out, "hostname") == "hall")
check("CRLF: nothing else changes", out.replace(b"hostname=hall", b"hostname=eo1") == crlf)
check("spaces around = (as eo1-config allows)", w(b"a=1\n  hostname = eo1\nb=2\n", "hostname", "hall") ==
      b"a=1\nhostname=hall\nb=2\n")
check("a comment is not the setting: added at the end", w(b"# hostname=eo1\n", "hostname", "hall") ==
      b"# hostname=eo1\nhostname=hall\n")
check("hostnames= is another key", w(b"hostnames=x\n", "hostname", "hall") == b"hostnames=x\nhostname=hall\n")
check("no newline at the end: one is added first", w(b"a=1", "hostname", "hall") == b"a=1\nhostname=hall\n")
check("CRLF file without the line: added with CRLF", w(b"a=1\r\n", "hostname", "hall") == b"a=1\r\nhostname=hall\r\n")
check("two lines: the first one changes (eo1-config reads the first)",
      w(b"hostname=a\nhostname=b\n", "hostname", "hall") == b"hostname=hall\nhostname=b\n")
check("an empty value is replaced", w(b"hostname=\n", "hostname", "hall") == b"hostname=hall\n")
check("bytes that are not UTF-8 stay as they were",
      w(b"wifi_password=caf\xe9\nhostname=eo1\n", "hostname", "hall") == b"wifi_password=caf\xe9\nhostname=hall\n")
check("an empty or missing eo1.txt gets just the line", w(b"", "hostname", "hall") == b"hostname=hall\n")

# ---- the real agent in a Linux container: rename through the HTTP API
if os.environ.get("EO1_TEST_AGENT") == "1":
    if not (sys.platform.startswith("linux") and os.geteuid() == 0 and os.path.ismount("/media/eo1usb")):
        check("agent test needs root in a Linux container with /media/eo1usb mounted", False)
        sys.exit(1)
    boot = "/media/eo1usb/eo1.txt"
    with open(boot, "wb") as f:
        f.write(crlf)
    proc = subprocess.Popen([sys.executable, "/usr/local/lib/eo1/agent.py"], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)

    def api(query, path="/"):
        try:
            with urllib.request.urlopen("http://127.0.0.1:2324%s?%s" % (path, query), timeout=20) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    for _ in range(150):
        try:
            if api("cmd=version&token=t3st")[0] == 200:
                break
        except OSError:
            pass
        time.sleep(0.2)
    try:
        st, j = api("cmd=setName&name=Living%20room&token=t3st")
        check("setName: 200 and the new name in the answer", st == 200 and "living-room" in j.get("statustext", "")
              and j.get("name") == "living-room")
        data = open(boot, "rb").read()
        check("eo1.txt: hostname=living-room, CRLF kept, nothing else changed",
              data.replace(b"hostname=living-room", b"hostname=eo1") == crlf and get(data, "hostname") == "living-room")
        check("/etc/hostname and the hostname itself", open("/etc/hostname").read() == "living-room\n" and
              socket.gethostname() == "living-room")
        st, j = api("", "/bootstatus")
        check("the agent reports the new name", st == 200 and j.get("hostname") == "living-room")
        st, j = api("cmd=setName&name=LIVING%20ROOM&token=t3st")
        check("the same name again: nothing written", st == 200 and "already" in j.get("statustext", "") and
              open(boot, "rb").read() == data)
        st, j = api("cmd=setName&name=%21%21%21&token=t3st")
        check("nothing usable: 400 and eo1.txt untouched", st == 400 and open(boot, "rb").read() == data)
        st, j = api("cmd=setName&name=hall&token=wrong")
        check("wrong access code: 403 and eo1.txt untouched", st == 403 and open(boot, "rb").read() == data)
        st, j = api("cmd=setName&name=hall&token=t3st")
        check("a second rename replaces the line again", st == 200 and get(open(boot, "rb").read(), "hostname") == "hall"
              and open(boot, "rb").read().count(b"hostname=") == crlf.count(b"hostname="))
        # two renames at the same moment (a double tap, two phones): both answered, eo1.txt stays whole
        import threading
        res = []
        ths = [threading.Thread(target=lambda n=n: res.append(api("cmd=setName&name=%s&token=t3st" % n)))
               for n in ("kitchen", "hallway")]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        data = open(boot, "rb").read()
        now = get(data, "hostname")
        check("two renames at once: both answered, eo1.txt whole with one of the names",
              [r[0] for r in res] == [200, 200] and now in ("kitchen", "hallway") and
              data.replace(b"hostname=" + now.encode(), b"hostname=eo1") == crlf, (res, now))
        check("two renames at once: the hostname is the one in eo1.txt", socket.gethostname() == now)
        check("no temporary file left on the boot partition or in /run", not [n for n in os.listdir("/media/eo1usb")
                                                                              if n.endswith(".tmp")]
              and not [n for n in os.listdir("/run") if n.startswith("eo1-eo1txt")])
    finally:
        proc.terminate()

sys.exit(1 if failed else 0)
