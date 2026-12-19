"""List the contents of a public Dropbox shared folder (the folders and files inside an Emaar agent pack).

Uses the same endpoint the Dropbox web page uses; no Dropbox account or API key is needed.
"""
import secrets
import time
import urllib.parse as up

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
ENDPOINT = "https://www.dropbox.com/list_shared_link_folder_entries"
CACHE_SECONDS = 6 * 3600

_session = requests.Session()
_session.headers.update({"User-Agent": UA})
_cache = {}


def parse_link(href: str) -> dict:
    """https://www.dropbox.com/scl/fo/<key>/<hash>/<sub/path>?rlkey=.. or /sh/<key>/<hash>/<sub/path>"""
    u = up.urlparse(href)
    parts = [p for p in u.path.split("/") if p]
    if parts and parts[0] == "scl":
        link_type, i = "c", 2
    else:
        link_type, i = "s", 1
    params = {
        "link_key": parts[i],
        "link_type": link_type,
        "secure_hash": parts[i + 1] if len(parts) > i + 1 else "h",
        "sub_path": ("/" + "/".join(up.unquote(p) for p in parts[i + 2:])) if len(parts) > i + 2 else "",
    }
    rlkey = up.parse_qs(u.query).get("rlkey")
    if rlkey:
        params["rlkey"] = rlkey[0]
    return params


def direct(href: str) -> str:
    """Download link for a file (or a zip of a folder)."""
    u = up.urlparse(href)
    q = up.parse_qs(u.query)
    q["dl"] = ["1"]
    return up.urlunparse(u._replace(query=up.urlencode(q, doseq=True)))


def _csrf(warm_url: str) -> str:
    tok = _session.cookies.get("__Host-js_csrf")
    if not tok:
        try:
            _session.get(warm_url, timeout=30)
        except requests.RequestException:
            pass
        tok = _session.cookies.get("__Host-js_csrf")
    if not tok:
        tok = secrets.token_urlsafe(18)
        _session.cookies.set("__Host-js_csrf", tok, domain="www.dropbox.com", path="/")
    return tok


def list_folder(href: str) -> list:
    """Returns [{name, is_dir, bytes, href}] sorted: folders first, then files."""
    hit = _cache.get(href)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    params = parse_link(href)
    for attempt in range(2):
        data = dict(params, is_xhr="true", t=_csrf(href))
        r = _session.post(ENDPOINT, data=data, timeout=30,
                          headers={"Origin": "https://www.dropbox.com", "Referer": href})
        if r.status_code == 403 and attempt == 0:
            _session.cookies.clear()
            continue
        r.raise_for_status()
        break
    js = r.json()
    items = [{
        "name": e.get("filename", "?"),
        "is_dir": bool(e.get("is_dir")),
        "bytes": e.get("bytes") or 0,
        "href": e.get("href", ""),
    } for e in js.get("entries", []) if e.get("href")]
    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    _cache[href] = (time.time(), items)
    return items


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return ""
