"""List and download files from a public ("anyone with the link") Google Drive folder. No API key needed."""
import html
import re
import time

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
CACHE_SECONDS = 3600
MAX_BYTES = 48 * 1024 * 1024
_cache = {}
_s = requests.Session()
_s.headers.update({"User-Agent": UA})

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".heic")
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".avi", ".mkv")


def folder_id(url: str):
    m = re.search(r"/folders/([A-Za-z0-9_-]{10,})", url or "") or re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", url or "")
    return m.group(1) if m else None


def kind(name: str, is_dir=False):
    low = name.lower()
    if is_dir:
        return "dir"
    if low.endswith(IMAGE_EXT):
        return "image"
    if low.endswith(VIDEO_EXT):
        return "video"
    return "file"


def parse_embedded(page: str):
    items = []
    for seg in page.split('class="flip-entry"')[1:]:
        m = re.search(r'id="entry-([A-Za-z0-9_-]+)"', seg)
        if not m:
            continue
        fid = m.group(1)
        t = re.search(r'flip-entry-title">(.*?)</div>', seg, re.S)
        name = html.unescape(re.sub(r"<[^>]+>", "", t.group(1)).strip()) if t else fid
        href = re.search(r'href="([^"]+)"', seg)
        is_dir = bool(href and "/folders/" in href.group(1))
        items.append({"id": fid, "name": name, "is_dir": is_dir, "kind": kind(name, is_dir)})
    order = {"dir": 0, "image": 1, "video": 2, "file": 3}
    items.sort(key=lambda x: (order[x["kind"]], x["name"].lower()))
    return items


def list_folder(fid: str):
    hit = _cache.get(fid)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    r = _s.get("https://drive.google.com/embeddedfolderview", params={"id": fid}, timeout=30)
    r.raise_for_status()
    items = parse_embedded(r.text)
    _cache[fid] = (time.time(), items)
    return items


def view_url(fid: str, is_dir=False):
    return f"https://drive.google.com/drive/folders/{fid}" if is_dir else f"https://drive.google.com/file/d/{fid}/view"


def download(fid: str):
    """Returns bytes, or None if the file is bigger than Telegram allows a bot to send."""
    url = "https://drive.usercontent.google.com/download"
    with _s.get(url, params={"id": fid, "export": "download", "confirm": "t"}, stream=True, timeout=180) as r:
        r.raise_for_status()
        size = int(r.headers.get("Content-Length") or 0)
        if size > MAX_BYTES:
            return None
        buf = bytearray()
        for chunk in r.iter_content(1 << 16):
            buf += chunk
            if len(buf) > MAX_BYTES:
                return None
        if buf[:15].lower().startswith(b"<!doctype html") or buf[:5].lower() == b"<html":
            raise ValueError("Drive returned a web page instead of the file")
        return bytes(buf)
