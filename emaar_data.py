"""Loads Emaar's AGENTS_PACK_LINKS.xlsx (live from Dropbox) into a simple structure.

Each sheet (tab) is a community, e.g. "DUBAI HILLS ESTATE".
Rows under the header (PROJECT | AGENT PACK | languages...) are projects.
Rows like DESTINATION VIDEO / CONSTRUCTION UPDATES are community media.
Sheets DOCS / EMAAR BRAND / CAMPAIGNS are marketing material for the agent only.
"""
import io
import json
import os
import re
import time

import requests
from openpyxl import load_workbook

HEADER_WORDS = {"PROJECT", "DOCUMENT", "VIDEO", "CAMPAIGN"}
MEDIA_WORDS = ("DESTINATION", "CONSTRUCTION", "PROPERTY VIEWS", "VIDEO", "CREATIVES")
AGENT_ONLY_SHEETS = {"DOCS", "EMAAR BRAND", "CAMPAIGNS"}
URL_RE = re.compile(r"https?://\S+")

CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "emaar_cache.json")


def to_direct(url: str) -> str:
    """Turn a Dropbox share link into a direct-download link."""
    url = url.replace("dl=0", "dl=1")
    if "dropbox.com" in url and "dl=1" not in url:
        url += ("&" if "?" in url else "?") + "dl=1"
    return url


def _cell_url(cell):
    if cell.hyperlink is not None and cell.hyperlink.target:
        return cell.hyperlink.target.strip()
    if isinstance(cell.value, str):
        m = URL_RE.search(cell.value)
        if m:
            return m.group(0).strip()
    return None


def parse_workbook(content: bytes) -> dict:
    wb = load_workbook(io.BytesIO(content), data_only=True)
    communities = []
    for ws in wb.worksheets:
        name = ws.title.strip()
        header = None
        projects, media = [], []
        for row in ws.iter_rows():
            first = row[0].value if row else None
            first = " ".join(str(first).split()) if first is not None else ""
            if header is None:
                if first.upper() in HEADER_WORDS:
                    header = [" ".join(str(c.value).split()) if c.value else "" for c in row]
                continue
            url = None
            for c in row[1:]:
                url = _cell_url(c)
                if url:
                    break
            if not first or not url:
                continue
            langs = []
            for i, c in enumerate(row[2:], start=2):
                if i < len(header) and c.value and str(c.value).strip():
                    langs.append(header[i].title())
            item = {"name": first.title() if first.isupper() else first, "url": url, "langs": langs}
            if header[0].upper() == "PROJECT" and not first.upper().startswith(MEDIA_WORDS):
                projects.append(item)
            else:
                media.append(item)
        if projects or media:
            communities.append({
                "name": name.title(),
                "agent_only": name.upper() in AGENT_ONLY_SHEETS,
                "projects": projects,
                "media": media,
            })
    return {"loaded_at": time.strftime("%Y-%m-%d %H:%M"), "communities": communities}


def load(source_url: str, force: bool = False, max_age_hours: float = 12) -> dict:
    """Download and parse the sheet; fall back to the last good copy if Dropbox fails."""
    if not force and os.path.exists(CACHE_FILE):
        age = (time.time() - os.path.getmtime(CACHE_FILE)) / 3600
        if age < max_age_hours:
            with open(CACHE_FILE, encoding="utf-8") as f:
                return json.load(f)
    try:
        r = requests.get(to_direct(source_url), timeout=60)
        r.raise_for_status()
        data = parse_workbook(r.content)
        if not data["communities"]:
            raise ValueError("sheet parsed but no communities found")
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        return data
    except Exception:
        if os.path.exists(CACHE_FILE):
            with open(CACHE_FILE, encoding="utf-8") as f:
                return json.load(f)
        raise
