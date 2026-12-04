#!/usr/bin/env python3
"""eo1-gallery-sync: keep a copy of the frame's pictures and videos on its own storage, so it keeps showing
them when nothing else is reachable.

Three sources:
  immich  immich_url and immich_albums in eo1.conf: the pictures of one or more albums on your own Immich server,
          read with an API key (state/immich-key on the boot partition, never in a URL or eo1.txt). Each picture
          is fetched once, fitted to the portrait panel (1080x1920) on the frame and kept in eo1-gallery/; the
          album names become the frame's albums. Videos are left out for now.
  github  github_repo in eo1.conf: the branch "eo1" of a GitHub gallery (gallery-template/), fetched with git
          over SSH with the frame's own read-only deploy key (state/github-deploy on the boot partition, made on
          the frame; only its public half is on GitHub) into eo1-github/ - a shallow checkout, old objects
          pruned after each change. Falls back to the GitHub API with a read token (state/github-token).
  server  otherwise: the active playlist of a server on the LAN (optional), from
          /api/frame/playlist - the same EO1-ready files the frame streams (exact-size pictures, the videos'
          native variants and posters). With the PC off, the frame then plays the same playlist on its own.

Only missing or changed files are downloaded; files no longer in the source are deleted; the local manifest
(same format for both sources) is written last. Storage: Android's old CACHE partition (ext4, mounted at
/media/eo1gallery by media-eo1gallery.mount), directory eo1-gallery/. Every file goes to .part, is flushed and
renamed, so a power cut never leaves half a picture; the eMMC is written only when the source changes.
Run by eo1-gallery-sync.timer (2 min after boot, then every minute) and by the agent when settings change.
"""
import atexit
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CONF = "/etc/eo1/eo1.conf"
TOKEN = "/media/eo1usb/state/github-token"
IMMICH_KEY = "/media/eo1usb/state/immich-key"
DEPLOY_KEY = "/media/eo1usb/state/github-deploy"
KNOWN_HOSTS = "/media/eo1usb/state/github_known_hosts"
ROOT = "/media/eo1gallery"
STORE = ROOT + "/eo1-gallery"                    # the server's playlist (and the API-token GitHub mode)
GIT_STORE = ROOT + "/eo1-github"                 # the GitHub gallery checkout (deploy key mode)
ACTIVE = ROOT + "/active"                        # which of the two the player reads
INDEX = os.path.join(STORE, ".index.json")       # local path -> version (sha256 or source URL) of what is here
GIT_ENOSPC = "/run/eo1-git-enospc"               # remembers a remote SHA that failed with ENOSPC (stops 1-min wear loop)
ETAG_CACHE = "/run/eo1-sync-etag.json"           # RAM-only ETag cache for conditional 304 polling (zero eMMC wear)
IMMICH_CACHE = "/run/eo1-immich-cache.json"      # RAM-only Immich album cache (zero eMMC wear)
IMMICH_CACHE_TTL = 1200                          # refresh unchanged Immich albums every 20 min for in-place EXIF edits
GIT_BLOBS_NAME = ".eo1-blobs.json"               # tracks checked-out blob OIDs/sizes for incremental blobless fetch
GITHUB_API = "https://api.github.com"
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
SAFE_REL_RE = re.compile(r"^(img|vid)/[A-Za-z0-9._-]+$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")

_ORIG_URLOPEN = urllib.request.urlopen
_HTTP_POOL = {}
_HTTP_POOL_MAX = 8


def _close_http_pool():
    for conn in list(_HTTP_POOL.values()):
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    _HTTP_POOL.clear()


atexit.register(_close_http_pool)


def _has_header(headers, name):
    low = name.lower()
    return any(k.lower() == low for k in (headers or ()))


def _with_gzip_header(headers, gzip_ok=True):
    h = dict(headers or {})
    if not gzip_ok or _has_header(h, "Accept-Encoding"):
        return h
    accept = next((v for k, v in h.items() if k.lower() == "accept"), "")
    if accept.lower().startswith(("image/", "video/")):
        return h
    h["Accept-Encoding"] = "gzip"
    return h


def _is_gzip(headers):
    ce = headers.get("Content-Encoding") or ""
    return "gzip" in [p.strip().lower() for p in ce.split(",")]


def _load_ram_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_ram_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _proxy_configured():
    return any(os.environ.get(k) for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"))


class _PooledResponse:
    def __init__(self, key, conn, resp):
        self._key = key
        self._conn = conn
        self._resp = resp
        self.headers = resp.headers
        self.status = resp.status

    def read(self, amt=None):
        return self._resp.read() if amt is None else self._resp.read(amt)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        conn, resp = self._conn, self._resp
        self._conn = None
        if exc_type is None and not resp.will_close and resp.isclosed():
            if len(_HTTP_POOL) >= _HTTP_POOL_MAX:
                old_key = next(iter(_HTTP_POOL))
                old_conn = _HTTP_POOL.pop(old_key, None)
                if old_conn is not None:
                    try:
                        old_conn.close()
                    except Exception:  # noqa: BLE001
                        pass
            _HTTP_POOL[self._key] = conn
        else:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        return False


def _http_open(url, headers=None, data=None, timeout=120):
    """Per-host keep-alive HTTP/HTTPS request with 1x reconnect on stale sockets and redirect handling.
    Falls back cleanly to urllib.request.urlopen when mocked or when an HTTP proxy is configured."""
    if urllib.request.urlopen is not _ORIG_URLOPEN or _proxy_configured():
        req = urllib.request.Request(url, headers=dict(headers or {}), data=data)
        return urllib.request.urlopen(req, timeout=timeout)
    cur_url = url
    cur_headers = dict(headers or {})
    cur_data = data
    for _ in range(6):
        parts = urllib.parse.urlsplit(cur_url)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https") or not parts.hostname:
            req = urllib.request.Request(cur_url, headers=cur_headers, data=cur_data)
            return urllib.request.urlopen(req, timeout=timeout)
        host = parts.hostname
        port = parts.port or (443 if scheme == "https" else 80)
        target = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
        method = "POST" if cur_data is not None else "GET"
        key = (scheme, host, port)
        resp = None
        conn = None
        for attempt in range(2):
            conn = _HTTP_POOL.pop(key, None)
            reused = conn is not None
            if conn is None:
                if scheme == "https":
                    conn = http.client.HTTPSConnection(host, port, timeout=timeout,
                                                       context=ssl.create_default_context())
                else:
                    conn = http.client.HTTPConnection(host, port, timeout=timeout)
            else:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
            try:
                conn.request(method, target, body=cur_data, headers=cur_headers)
                resp = conn.getresponse()
                break
            except (http.client.HTTPException, OSError) as e:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                if reused and attempt == 0:
                    continue
                if isinstance(e, TimeoutError):
                    raise
                raise urllib.error.URLError(e) from e
        if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
            loc = urllib.parse.urljoin(cur_url, resp.getheader("Location"))
            try:
                resp.read(65536)
            except Exception:  # noqa: BLE001
                pass
            if not resp.will_close and resp.isclosed():
                _HTTP_POOL[key] = conn
            else:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
            next_parts = urllib.parse.urlsplit(loc)
            if (next_parts.scheme.lower(), next_parts.hostname, next_parts.port) != (scheme, host, parts.port):
                cur_headers = {k: v for k, v in cur_headers.items()
                               if k.lower() not in ("authorization", "x-api-key")}
            if resp.status == 303 or (resp.status in (301, 302) and cur_data is not None):
                cur_data = None
            cur_url = loc
            continue
        if resp.status >= 400 or resp.status == 304:
            err_body = b""
            try:
                err_body = resp.read(65536)
            except Exception:  # noqa: BLE001
                pass
            if not resp.will_close and resp.isclosed():
                _HTTP_POOL[key] = conn
            else:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
            raise urllib.error.HTTPError(cur_url, resp.status, resp.reason, resp.headers, io.BytesIO(err_body))
        return _PooledResponse(key, conn, resp)
    raise urllib.error.URLError("too many redirects")


def _read_response(r, limit=None):
    cl = int(r.headers.get("Content-Length") or 0)
    if limit and cl > limit:
        raise RuntimeError("too big for the EO1 (%d MB)" % (cl >> 20))
    out = r.read(limit + 1) if limit else r.read()
    if limit and len(out) > limit:
        raise RuntimeError("too big for the EO1")
    if _is_gzip(r.headers) and out:
        if limit:
            with gzip.GzipFile(fileobj=io.BytesIO(out)) as gz:
                out = gz.read(limit + 1)
            if len(out) > limit:
                raise RuntimeError("too big for the EO1")
        else:
            out = gzip.decompress(out)
    return out


def _get_conditional(url, headers, timeout=60):
    """GET with Accept-Encoding: gzip and ETag/If-None-Match stored in tmpfs (ETAG_CACHE).
    Returns (bytes, False) on 200 OK or (None, True) on 304 Not Modified."""
    etags = _load_ram_json(ETAG_CACHE)
    etag = etags.get(url)
    req_headers = _with_gzip_header(headers, gzip_ok=True)
    if etag and not _has_header(req_headers, "If-None-Match"):
        req_headers["If-None-Match"] = etag
    try:
        with _http_open(url, req_headers, timeout=timeout) as r:
            body = _read_response(r)
            new_etag = r.headers.get("ETag")
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, True
        raise
    if new_etag:
        if etags.get(url) != new_etag:
            if len(etags) >= 32:
                etags.clear()
            etags[url] = new_etag
            _save_ram_json(ETAG_CACHE, etags)
    elif url in etags:
        etags.pop(url, None)
        _save_ram_json(ETAG_CACHE, etags)
    return body, False


def safe_branch(branch):
    b = (branch or "eo1").strip()
    if not BRANCH_RE.fullmatch(b) or ".." in b or b.endswith(("/", ".")):
        raise RuntimeError("invalid github_branch")
    return b


def safe_store_path(rel):
    """Ensure a relative path from a remote manifest stays strictly inside STORE/(img|vid)/."""
    if not isinstance(rel, str) or not SAFE_REL_RE.fullmatch(rel) or ".." in rel:
        raise RuntimeError("invalid gallery path: %r" % (rel,))
    base = os.path.realpath(STORE)
    dst = os.path.realpath(os.path.join(base, rel))
    if not dst.startswith(base + os.sep):
        raise RuntimeError("gallery path escapes store: %r" % (rel,))
    return dst


def log(*a):
    print(*a, flush=True)


def conf():
    c = {}
    try:
        for line in open(CONF, encoding="utf-8"):
            if "=" in line:
                k, v = line.strip().split("=", 1)
                c[k.strip()] = v.strip()
    except OSError:
        pass
    return c


def fetch(url, dst, headers, sha=None, fit=False, immich_size=None):
    """download to dst (via .part, flushed); sha256 checked when the source gives one; fit: a picture made to fit
    the portrait panel first (Immich: the original can be a 50 MB camera file)"""
    if fit:
        return fetch_fitted(url, dst, headers, size=immich_size)
    tmp = dst + ".part"
    h = hashlib.sha256()
    try:
        with _http_open(url, headers, timeout=300) as r, open(tmp, "wb") as f:
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                h.update(b)
                f.write(b)
            f.flush()
            os.fsync(f.fileno())
        if sha and h.hexdigest() != sha:
            raise RuntimeError("checksum mismatch")
        os.replace(tmp, dst)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def fit_picture(data, dst):
    """A picture (any size Pillow reads) -> at most 1080x1920, turned upright, JPEG; written via .part and flushed.
    The same fitting as a picture sent from the phone. draft() lets a big JPEG decode at a fraction of its size,
    so a 24-megapixel photo never needs hundreds of MB on the EO1."""
    from PIL import Image, ImageOps
    im = Image.open(io.BytesIO(data))
    if im.format == "JPEG":
        im.draft("RGB", (2560 * 2, 2560 * 2))
    im = ImageOps.exif_transpose(im) or im
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (0, 0, 0))
        bg.paste(im, mask=im.getchannel("A"))
        im = bg
    im = im.convert("RGB")
    w, h = im.size
    s = min(2560 / max(w, h), 1920 / min(w, h))
    if s < 1:
        im = im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS, reducing_gap=3.0)
    tmp = dst + ".part"
    try:
        with open(tmp, "wb") as f:
            im.save(f, "JPEG", quality=88, subsampling=2, optimize=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dst)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def get(url, headers, timeout=120, data=None, limit=None, gzip_ok=True):
    req_headers = _with_gzip_header(headers, gzip_ok=gzip_ok)
    with _http_open(url, req_headers, data=data, timeout=timeout) as r:
        return _read_response(r, limit=limit)


def fetch_fitted(url, dst, headers, size=None):
    """Immich: the full-size picture (what Immich shows full screen; a JPEG for any original), else its preview
    (1440 pixels) when the full one cannot be read here: a format Pillow does not know, a raw camera file over
    30 MB (kept out of the EO1's 1 GB of memory), or a key without the asset.download permission."""
    img_headers = {k: v for k, v in (headers or {}).items() if k.lower() not in ("accept", "accept-encoding")}
    img_headers["Accept"] = "image/*,*/*;q=0.8"
    if "?size=" in url:
        urls = [url]
    else:
        pref = (size or "").strip().lower()
        sizes = ("preview",) if pref == "preview" else ("fullsize", "preview")
        urls = [url + "?size=" + s for s in sizes]
    last = None
    for target in urls:
        try:
            fit_picture(get(target, img_headers, timeout=300, limit=30 << 20, gzip_ok=False), dst)
            return
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (401, 404):
                break
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
            break
        except Exception as e:  # noqa: BLE001 - try the smaller one
            last = e
    raise RuntimeError("could not read the picture: %s" % last)


# ------------------------------------------------------------------ sources -> (manifest, {path: (url, version, size, sha)})
def from_github(c):
    repo, branch = c["github_repo"], safe_branch(c.get("github_branch"))
    with open(TOKEN, encoding="utf-8") as f:
        token = f.read().strip()
    headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github.raw",
               "User-Agent": "eo1-gallery-sync", "X-GitHub-Api-Version": "2022-11-28"}
    url = lambda p: "%s/repos/%s/contents/%s?ref=%s" % (GITHUB_API, repo, p, urllib.parse.quote(branch, safe=""))
    raw, not_modified = _get_conditional(url("manifest.json"), headers, timeout=60)
    if not_modified:
        return None, None, headers
    manifest = json.loads(raw)
    files = {}
    valid_items = []
    for it in manifest.get("items", []):
        ok = True
        for k in ("file", "poster"):
            if it.get(k):
                if not isinstance(it[k], str) or not SAFE_REL_RE.fullmatch(it[k]) or ".." in it[k]:
                    log("ignoring unsafe manifest path:", it[k])
                    ok = False
                    break
        if not ok:
            continue
        valid_items.append(it)
        for k in ("file", "poster"):
            if it.get(k):
                sha = it.get(k + "_sha256")
                files[it[k]] = (url(it[k]), sha, it.get(k + "_size") or 0, sha)
    manifest["items"] = valid_items
    return manifest, files, headers


def immich_assets(base, headers, album):
    """All assets of one album: the search API, paged (current Immich), else the album's own list (older ones)."""
    out, page, seen_pages = [], 1, set()
    try:
        while page and page not in seen_pages and len(seen_pages) < 500:
            seen_pages.add(page)
            body = json.dumps({"albumIds": [album], "type": "IMAGE", "isTrashed": False,
                               "page": page, "size": 500, "withExif": True}).encode()
            r = json.loads(get(base + "/api/search/metadata", dict(headers, **{"Content-Type": "application/json"}),
                               data=body))
            out += r.get("assets", {}).get("items", [])
            page = r.get("assets", {}).get("nextPage")
            page = int(page) if page else 0
        return out
    except urllib.error.HTTPError as e:
        if e.code not in (400, 404):
            raise
    return json.loads(get(base + "/api/albums/" + album, headers)).get("assets", [])


def from_immich(c):
    base = c["immich_url"].rstrip("/")
    with open(IMMICH_KEY, encoding="utf-8") as f:
        api_key = f.read().strip()
    api_headers = {"x-api-key": api_key, "Accept": "application/json",
                   "User-Agent": "eo1-gallery-sync"}
    img_headers = {"x-api-key": api_key, "Accept": "image/*,*/*;q=0.8",
                   "User-Agent": "eo1-gallery-sync"}
    albums = [a.strip() for a in c.get("immich_albums", "").split(",") if a.strip()]
    if not albums:
        raise RuntimeError("no Immich album chosen")
    pref_size = (c.get("immich_size") or "").strip().lower()
    cache = _load_ram_json(IMMICH_CACHE)
    cache_dirty = False
    now = time.time()
    items, files, seen = [], {}, set()
    for album in albums:
        if not SAFE_ID_RE.fullmatch(album):
            raise RuntimeError("invalid Immich album id")
        info = json.loads(get(base + "/api/albums/%s?withoutAssets=true" % album, api_headers))
        name = (info.get("albumName") or "Immich").strip()
        has_sig = any(info.get(k) is not None for k in ("updatedAt", "assetCount", "lastModifiedAssetTimestamp"))
        sig = [
            name,
            info.get("updatedAt") or "",
            info.get("assetCount"),
            info.get("lastModifiedAssetTimestamp") or "",
        ]
        ckey = base + "|" + album
        cached = cache.get(ckey) if has_sig else None
        if (isinstance(cached, dict) and cached.get("sig") == sig
                and (now - float(cached.get("ts") or 0)) < IMMICH_CACHE_TTL
                and isinstance(cached.get("entries"), list)):
            entries = cached["entries"]
        else:
            entries = []
            for a in immich_assets(base, api_headers, album):
                aid = a.get("id")
                if a.get("type") != "IMAGE" or a.get("isTrashed") or not isinstance(aid, str) \
                        or not SAFE_ID_RE.fullmatch(aid):
                    continue                             # videos: later
                exif = a.get("exifInfo") or {}
                entries.append({
                    "aid": aid,
                    "version": "%s|%s" % (a.get("checksum"), a.get("thumbhash")),
                    "title": (exif.get("description") or "").strip()[:120],
                    "taken": a.get("fileCreatedAt") or a.get("localDateTime") or "",
                })
            if has_sig:
                cache[ckey] = {"sig": sig, "ts": now, "entries": entries}
                cache_dirty = True
        for e in entries:
            aid = e["aid"]
            if aid in seen:
                continue                             # an asset in two albums: once
            seen.add(aid)
            p = "img/im-%s.jpg" % aid
            u = base + "/api/assets/%s/thumbnail" % aid
            if pref_size == "preview":
                u += "?size=preview"
            # a new version only when the picture itself changed (checksum) or was edited (rotated: thumbhash)
            files[p] = (u, e["version"], 0, None)
            items.append({"id": "im-" + aid, "type": "image", "file": p, "album": name,
                          "title": e["title"], "taken": e["taken"]})
    if cache_dirty:
        if len(cache) > 64:
            for k in sorted(cache, key=lambda k: float((cache.get(k) or {}).get("ts") or 0))[:-32]:
                cache.pop(k, None)
        _save_ram_json(IMMICH_CACHE, cache)
    items.sort(key=lambda it: it["taken"])           # oldest first, as the album in Immich
    for it in items:
        del it["taken"]
    manifest = {"version": 1, "from": "immich", "settings": {"shuffle": True}, "items": items}
    return manifest, files, img_headers


def from_server(c):
    if not c.get("server"):
        raise RuntimeError("no server configured")
    base = c["server"].split("/frame")[0]
    headers = {"User-Agent": "eo1-gallery-sync"}
    raw, not_modified = _get_conditional(base + "/api/frame/playlist?scr=1080x1920", headers, timeout=30)
    if not_modified:
        return None, None, headers
    pl = json.loads(raw)
    items, files = [], {}
    for it in pl.get("items", []):
        typ = it.get("type") or "image"
        entry = {"id": "srv-%s" % it.get("id"), "type": "image", "title": it.get("title"),
                 "duration": int(it.get("effective_duration") or it.get("duration") or 60)}
        if typ in ("video", "gif"):
            native = (it.get("native") or {}).get("url")
            if not native:
                continue                              # not transcoded yet: next run
            entry["type"] = "video"
            entry["file"] = "vid/" + os.path.basename(native)
            files[entry["file"]] = (base + native, native, it.get("size") or 0, None)
            if it.get("poster"):
                entry["poster"] = "img/" + os.path.basename(it["poster"])
                files[entry["poster"]] = (base + it["poster"], it["poster"], 0, None)
        else:
            if not it.get("url"):
                continue
            entry["file"] = "img/" + os.path.basename(it["url"])
            files[entry["file"]] = (base + it["url"], it["url"], it.get("size") or 0, None)
        items.append(entry)
    src = pl.get("source") or {}
    manifest = {"version": 1, "from": "server:%s" % src.get("name"),
                "settings": {"shuffle": bool(src.get("shuffle", True)), "transition": pl.get("transition", 3)},
                "items": items}
    return manifest, files, headers


def set_active(name):
    """tell the player which copy to play (atomic); the other copy is removed to keep the 512 MB free"""
    old = open(ACTIVE).read().strip() if os.path.exists(ACTIVE) else ""
    if old != name:
        with open(ACTIVE + ".tmp", "w") as f:
            f.write(name)
            f.flush()
            os.fsync(f.fileno())
        os.replace(ACTIVE + ".tmp", ACTIVE)
        other = GIT_STORE if name == "eo1-gallery" else STORE
        shutil.rmtree(other, ignore_errors=True)
        log("now playing from", name)
    return old != name


def _copy_secret(src, dst):
    with open(src, "rb") as f:
        data = f.read()
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def git_sync(c):
    """the GitHub gallery with git over SSH and the frame's deploy key; returns True when something changed"""
    repo, branch = c["github_repo"], safe_branch(c.get("github_branch"))
    key_tmp = "/run/eo1-github-key"
    kh_tmp = "/run/eo1-github-known"
    _copy_secret(DEPLOY_KEY, key_tmp)
    try:
        shutil.copyfile(KNOWN_HOSTS, kh_tmp)
        env = dict(os.environ, GIT_SSH_COMMAND="ssh -i %s -o IdentitiesOnly=yes -o BatchMode=yes "
                   "-o StrictHostKeyChecking=yes -o UserKnownHostsFile=%s "
                   "-o ControlMaster=auto -o ControlPath=/run/eo1-git-ssh-%%r@%%h:%%p -o ControlPersist=30"
                   % (key_tmp, kh_tmp))

        def git(*a, check=True):
            r = subprocess.run(["git", "-C", GIT_STORE] + list(a), capture_output=True, text=True, env=env, timeout=1800)
            if check and r.returncode:
                raise RuntimeError("git %s: %s" % (a[0], r.stderr.strip()[-300:]))
            return r.stdout.strip()

        return git_update(git, "git@github.com:%s.git" % repo, branch)
    finally:
        for p in (key_tmp, kh_tmp):
            try:
                os.unlink(p)
            except OSError:
                pass


def git_leftovers():
    """What an interrupted fetch or a power cut leaves in the store's .git: half-written packs (tmp_*) and lock
    files. Only this service uses the store, one run at a time, so here they are always stale - and a 150 MB
    half pack left behind once filled the partition and locked every later sync out."""
    freed = 0
    for base, _, files in os.walk(os.path.join(GIT_STORE, ".git")):
        for n in files:
            if n.startswith("tmp_") or n.startswith(".tmp-") or n.endswith(".lock"):
                path = os.path.join(base, n)
                try:
                    freed += os.path.getsize(path)
                    os.remove(path)
                except OSError:
                    pass
    if freed:
        log("removed %d MB left behind by an interrupted sync" % (freed >> 20))


def _git_reset_objects(gd):
    def force(fn, path, _):                      # git makes its packs read-only: allow and try again
        os.chmod(path, 0o644)
        fn(path)
    shutil.rmtree(os.path.join(gd, "objects"), onerror=force)
    if os.path.exists(os.path.join(gd, "objects")):
        raise RuntimeError("could not clear the old gallery objects")
    os.makedirs(os.path.join(gd, "objects", "pack"), exist_ok=True)
    os.makedirs(os.path.join(gd, "objects", "info"), exist_ok=True)
    for n in ("index", "shallow", "FETCH_HEAD", "ORIG_HEAD", "packed-refs"):
        try:
            os.remove(os.path.join(gd, n))
        except OSError:
            pass
    # refs too: a ref to the old build (refs/remotes/origin/...) makes the fetch bring the old build back
    shutil.rmtree(os.path.join(gd, "refs"), ignore_errors=True)
    os.makedirs(os.path.join(gd, "refs", "heads"), exist_ok=True)
    os.makedirs(os.path.join(gd, "refs", "tags"), exist_ok=True)
    shutil.rmtree(os.path.join(gd, "logs"), ignore_errors=True)
    with open(os.path.join(gd, "HEAD"), "w") as f:
        f.write("ref: refs/heads/eo1-none" + chr(10))


def _parse_ls_tree(out):
    blobs = {}
    if not out:
        return blobs
    for rec in out.split("\x00"):
        if not rec:
            continue
        meta, sep, path = rec.partition("\t")
        if not sep or not path or path.startswith("/") or ".." in path.split("/") \
                or path in (".git", GIT_BLOBS_NAME) or path.startswith(".git/"):
            continue
        parts = meta.split()
        if len(parts) >= 3 and parts[1] == "blob":
            blobs[path] = parts[2]
    return blobs


def _load_git_blobs(blobs_path):
    try:
        with open(blobs_path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        if isinstance(v, dict) and isinstance(v.get("oid"), str):
            out[k] = {"oid": v["oid"], "size": v.get("size")}
        elif isinstance(v, str):
            out[k] = {"oid": v, "size": None}
    return out


def _save_git_blobs(blobs_path, tree_blobs):
    base_real = os.path.realpath(GIT_STORE)
    data = {}
    for path, oid in tree_blobs.items():
        dst = os.path.realpath(os.path.join(base_real, path))
        if not dst.startswith(base_real + os.sep):
            continue
        try:
            size = os.path.getsize(dst)
        except OSError:
            continue
        data[path] = {"oid": oid, "size": size}
    tmp = blobs_path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, blobs_path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def git_update(git, url, branch):
    """Bring the checkout to the branch's latest build; returns True when it changed. The gallery template makes a
    fresh commit for every build, so a change downloads the whole build again unless incremental blobless fetch can
    reuse unchanged working-tree blobs: the old objects are dropped BEFORE the download (the checkout the player
    shows stays), so the store peaks at two copies, not three."""
    branch = safe_branch(branch)
    git_leftovers()                              # first: a stale config.lock stops even "git remote"
    if not os.path.isdir(os.path.join(GIT_STORE, ".git")):
        os.makedirs(GIT_STORE, exist_ok=True)
        git("init", "-q")
        git("remote", "add", "origin", url)
    if git("config", "--get", "remote.origin.url", check=False) != url:   # only when it changed: checked every minute,
        git("remote", "set-url", "origin", url)                             # so a check without news writes nothing
    remote = git("ls-remote", "origin", "--", "refs/heads/" + branch).split()[:1]
    if not remote:
        raise RuntimeError("no branch %s in the gallery repository (has its build run yet?)" % branch)
    old = git("rev-parse", "-q", "--verify", "HEAD", check=False)
    if remote[0] == old:
        return False
    # avoid a 1-minute eMMC wear loop when the remote gallery is too large for the remaining space
    free_now = shutil.disk_usage(GIT_STORE).free
    try:
        skip = json.load(open(GIT_ENOSPC))
        if skip.get("sha") == remote[0] and free_now <= skip.get("free", 0) + (16 << 20):
            log("gallery (github, git): skipping %s (still too large for %d MB free)" % (remote[0][:12], free_now >> 20))
            return False
    except (OSError, ValueError):
        pass
    # the old build's objects out first: HEAD unborn, no index, no packs (the files on disk stay and keep playing)
    gd = os.path.join(GIT_STORE, ".git")
    blobs_path = os.path.join(GIT_STORE, GIT_BLOBS_NAME)
    prev_blobs = _load_git_blobs(blobs_path)
    _git_reset_objects(gd)

    incremental_ok = False
    new = None
    tree_blobs = None
    if prev_blobs:
        try:
            git("fetch", "-q", "--depth", "1", "--no-tags", "--filter=blob:none", "origin", "--", branch)
            new = git("rev-parse", "FETCH_HEAD")
            raw_tree = git("ls-tree", "-r", "-z", "FETCH_HEAD")
            tree_blobs = _parse_ls_tree(raw_tree)
            if not tree_blobs:
                raise RuntimeError("empty tree from ls-tree")
            base_real = os.path.realpath(GIT_STORE)
            changed_paths = []
            for path, oid in tree_blobs.items():
                dst = os.path.realpath(os.path.join(base_real, path))
                if not dst.startswith(base_real + os.sep):
                    raise RuntimeError("unsafe tree path: %r" % (path,))
                prev_info = prev_blobs.get(path)
                same = False
                if prev_info and prev_info.get("oid") == oid and os.path.isfile(dst):
                    prev_size = prev_info.get("size")
                    if prev_size is None or os.path.getsize(dst) == prev_size:
                        same = True
                if not same:
                    changed_paths.append(path)
            # check out media before manifest.json so interrupted updates leave manifest consistent
            changed_paths.sort(key=lambda p: (p == "manifest.json", p))
            for i in range(0, len(changed_paths), 100):
                git("checkout", "FETCH_HEAD", "--", *changed_paths[i:i + 100])
            for path in prev_blobs:
                if path not in tree_blobs:
                    dst = os.path.realpath(os.path.join(base_real, path))
                    if dst.startswith(base_real + os.sep):
                        try:
                            os.remove(dst)
                        except OSError:
                            pass
                        parent = os.path.dirname(dst)
                        while parent != base_real and parent.startswith(base_real + os.sep):
                            try:
                                os.rmdir(parent)
                            except OSError:
                                break
                            parent = os.path.dirname(parent)
            git("update-ref", "--no-deref", "HEAD", new)
            incremental_ok = True
        except Exception as e:  # noqa: BLE001 - fall back to full shallow fetch
            git_leftovers()
            if "No space left on device" in str(e) or shutil.disk_usage(GIT_STORE).free < (32 << 20):
                try:
                    with open(GIT_ENOSPC, "w") as f:
                        json.dump({"sha": remote[0], "free": shutil.disk_usage(GIT_STORE).free}, f)
                except OSError:
                    pass
                raise
            log("gallery (github, git): blobless fetch fallback:", e)
            _git_reset_objects(gd)
            git("config", "--unset", "remote.origin.partialclonefilter", check=False)
            git("config", "--unset", "remote.origin.promisor", check=False)

    if not incremental_ok:
        try:
            git("fetch", "-q", "--depth", "1", "--no-tags", "origin", "--", branch)
        except Exception as e:
            git_leftovers()                          # never leave a half pack behind to fill the partition
            if "No space left on device" in str(e) or shutil.disk_usage(GIT_STORE).free < (32 << 20):
                try:
                    with open(GIT_ENOSPC, "w") as f:
                        json.dump({"sha": remote[0], "free": shutil.disk_usage(GIT_STORE).free}, f)
                except OSError:
                    pass
            raise
        new = git("rev-parse", "FETCH_HEAD")
        git("-c", "advice.detachedHead=false", "checkout", "-q", "-f", "--detach", "FETCH_HEAD")
        git("clean", "-q", "-f", "-d")
        raw_tree = git("ls-tree", "-r", "-z", "FETCH_HEAD", check=False)
        tree_blobs = _parse_ls_tree(raw_tree)

    try:
        os.remove(GIT_ENOSPC)
    except OSError:
        pass
    if tree_blobs:
        _save_git_blobs(blobs_path, tree_blobs)
    # no "git gc": only the new build was fetched, and repacking it would need room for a whole third copy
    git_leftovers()
    log("gallery (github, git): now at", new[:12])
    return True


def save_index(index):
    with open(INDEX + ".tmp", "w", encoding="utf-8") as f:
        json.dump(index, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(INDEX + ".tmp", INDEX)


def main():
    c = conf()
    # deploy key mode needs git; without it (or without the key) the API mode with a read token below
    immich = bool(c.get("immich_url") and c.get("immich_albums") and os.path.exists(IMMICH_KEY))
    if not immich and c.get("github_repo") and os.path.exists(DEPLOY_KEY) and shutil.which("git") and os.path.ismount(ROOT):
        # free the old store BEFORE fetching if we are switching from eo1-gallery -> eo1-github
        if os.path.exists(ACTIVE) and open(ACTIVE).read().strip() != "eo1-github":
            shutil.rmtree(STORE, ignore_errors=True)
        try:
            changed = git_sync(c)
            changed = set_active("eo1-github") or changed
            if changed:
                notify_player()
            apply_control_from(os.path.join(GIT_STORE, "manifest.json"))
            return 0
        except Exception as e:  # noqa: BLE001 - offline or GitHub down: keep playing what is here
            log("github (git) not available:", e)
            return 1
    if not os.path.ismount("/media/eo1gallery"):
        log("gallery storage not mounted")
        return 1
    mode = "immich" if immich else "github" if c.get("github_repo") else "server"
    if mode == "github" and not os.path.exists(TOKEN):
        log("github_repo set but no token yet: using the server's playlist meanwhile")
        mode = "server"
    os.makedirs(os.path.join(STORE, "img"), exist_ok=True)
    os.makedirs(os.path.join(STORE, "vid"), exist_ok=True)
    if mode in ("github", "server") and not os.path.exists(os.path.join(STORE, "manifest.json")):
        try:
            os.remove(ETAG_CACHE)
        except OSError:
            pass
    try:
        manifest, files, headers = {"immich": from_immich, "github": from_github, "server": from_server}[mode](c)
    except Exception as e:  # noqa: BLE001 - offline, wrong token, no build yet: keep what is here
        log("%s not available: %s" % (mode, e))
        return 1
    if manifest is None:
        changed = set_active("eo1-gallery")
        log("gallery (%s): unchanged (304)" % mode)
        if changed and mode in ("github", "immich"):
            notify_player()
        return 0
    # free the old git checkout BEFORE downloading new files if switching sources
    if os.path.exists(ACTIVE) and open(ACTIVE).read().strip() != "eo1-gallery":
        shutil.rmtree(GIT_STORE, ignore_errors=True)
    try:
        index = json.load(open(INDEX))
    except (OSError, ValueError):
        index = {}
    changed = failed = dirty = 0
    for p in list(index):                             # no longer in the source: delete
        if p not in files:
            try:
                os.remove(safe_store_path(p))
            except (OSError, RuntimeError):
                pass
            index.pop(p)
            changed += 1
            dirty += 1
    for p, (url, version, size, sha) in files.items():
        try:
            dst = safe_store_path(p)
        except RuntimeError as e:
            log("skipping unsafe path:", e)
            failed += 1
            continue
        if index.get(p) == version and os.path.exists(dst):
            continue
        if shutil.disk_usage(STORE).free - max(size, 5e6) < 20e6:
            log("skipping (no space):", p)
            failed += 1
            continue
        try:
            fetch(url, dst, headers, sha, fit=mode == "immich", immich_size=c.get("immich_size"))
            index[p] = version
            changed += 1
            dirty += 1
            log("got", p, "%.1f MB" % (os.path.getsize(dst) / 1e6))
            if dirty >= 10:                           # flush incrementally so interrupted large syncs resume
                save_index(index)
                dirty = 0
        except Exception as e:  # noqa: BLE001
            log("failed", p, e)
            failed += 1
    if dirty:
        save_index(index)
    if failed and mode in ("github", "server"):
        try:
            os.remove(ETAG_CACHE)
        except OSError:
            pass
    # the local manifest lists only what is actually here
    manifest["items"] = [it for it in manifest.get("items", [])
                         if index.get(it.get("file")) and (not it.get("poster") or index.get(it["poster"]))]
    manifest["mode"] = mode
    changed += set_active("eo1-gallery")
    new = json.dumps(manifest, ensure_ascii=False).encode()
    path = os.path.join(STORE, "manifest.json")
    old = open(path, "rb").read() if os.path.exists(path) else b""
    if new != old:
        with open(path + ".tmp", "wb") as f:
            f.write(new)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path + ".tmp", path)
        changed += 1
    log("gallery (%s): %d items here, %d changes, %d failed" % (mode, len(manifest["items"]), changed, failed))
    if changed and mode in ("github", "immich"):
        notify_player()
    if mode == "github":
        apply_control(manifest)
    return 0 if not failed else 1


CONTROL_DONE = ROOT + "/control-applied.json"    # the control.json values the EO1 has already carried out


def agent(cmd, **params):
    """One command to the EO1's own agent (the same API the control page uses)."""
    q = urllib.parse.urlencode(dict(params, cmd=cmd, token=conf().get("token", "eo1")))
    with urllib.request.urlopen("http://127.0.0.1:2324/?" + q, timeout=30) as r:
        return json.loads(r.read().decode()).get("statustext", "")


def apply_control(manifest):
    """control.json from the gallery repo: carry out each value that changed since the last time, so a change
    made at home on the control page is not undone at every check - only a new edit on GitHub wins."""
    ctl = manifest.get("control")
    if not isinstance(ctl, dict):
        return
    try:
        done = json.load(open(CONTROL_DONE))
    except (OSError, ValueError):
        done = {}
    steps = {
        "screen": lambda v: agent("screenOn" if str(v).lower() in ("on", "true", "1") else "screenOff"),
        "brightness": lambda v: agent("setBrightness", value=round(max(1, min(100, float(v))) * 255 / 100)),
        "auto_brightness": lambda v: agent("autoBrightness", value="on" if v else "off"),
        "seconds_per_picture": lambda v: agent("interval", value=int(v)),
        "titles": lambda v: agent("titles", value="on" if v else "off"),
        "title_font": lambda v: agent("titles", font=v),
        "edges": lambda v: agent("titles", edges=v),
        "schedule": lambda v: agent("schedule", enabled="on" if v.get("enabled", True) else "off",
                                    off=v.get("off", ""), on=v.get("on", ""),
                                    off2=v.get("off2", ""), on2=v.get("on2", "")),
    }
    before = dict(done)
    for key, run in steps.items():
        if key in ctl and ctl[key] != done.get(key):
            try:
                log("control.json %s=%s: %s" % (key, json.dumps(ctl[key]), run(ctl[key])))
                done[key] = ctl[key]
            except Exception as e:  # noqa: BLE001 - a wrong value or the agent busy: tried again next time
                log("control.json %s: %s" % (key, e))
    if done == before:                           # nothing new: no write to the eMMC (this runs every minute)
        return
    with open(CONTROL_DONE + ".tmp", "w") as f:
        json.dump(done, f)
    os.replace(CONTROL_DONE + ".tmp", CONTROL_DONE)


def apply_control_from(path):
    try:
        apply_control(json.load(open(path, encoding="utf-8")))
    except (OSError, ValueError):
        pass


def notify_player():
    """the player re-reads the gallery at its next poll"""
    try:
        pid = int(subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", "eo1-player"],
                                 capture_output=True, text=True, timeout=5).stdout.strip() or 0)
        if pid:
            os.kill(pid, signal.SIGUSR1)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


if __name__ == "__main__":
    sys.exit(main())
