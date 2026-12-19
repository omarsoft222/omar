"""Emaar projects Telegram bot for a real estate agent.

Clients: browse Emaar communities/projects, search, ask for brochure & prices (lead capture),
subscribe to launch alerts, jump to WhatsApp.
Admin (the agent): gets every lead instantly with the project's agent-pack link, plus
/pack, /leads, /broadcast, /reload, /stats.
"""
import csv
import json
import logging
import os
import re
import time
from urllib.parse import quote

from telegram import (BotCommand, BotCommandScopeChat, InlineKeyboardButton as B, InlineKeyboardMarkup as KB, KeyboardButton,
                      ReplyKeyboardMarkup, ReplyKeyboardRemove, Update)
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          ConversationHandler, MessageHandler, filters)

import asyncio
import io

import requests

import dropbox_list
import inventory
import emaar_data
from texts import BUDGETS, t as _t

AGENT_NAME = os.environ.get("AGENT_NAME", "")


def t(key, lang, **kw):
    return _t(key, lang, agent=AGENT_NAME, **kw)


def load_env(path=".env"):
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_env()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in re.findall(r"\d+", os.environ.get("ADMIN_IDS", ""))}
SHEET_URL = os.environ.get("SHEET_URL", "")
WHATSAPP = re.sub(r"\D", "", os.environ.get("WHATSAPP", ""))
SHARE_PACK_WITH_CLIENTS = os.environ.get("SHARE_PACK_WITH_CLIENTS", "false").lower() == "true"

DATA_DIR = os.environ.get("DATA_DIR", "data")
USERS_FILE = os.path.join(DATA_DIR, "users.json")
LEADS_FILE = os.path.join(DATA_DIR, "leads.csv")
PAGE = 20
NAME, PHONE, BUDGET, PURPOSE = range(4)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("emaar-bot")
logging.getLogger("httpx").setLevel(logging.WARNING)  # never print the token in logs
os.makedirs(DATA_DIR, exist_ok=True)

DATA = {"communities": []}


def reload_data(force=False):
    global DATA
    DATA = emaar_data.load(SHEET_URL, force=force)
    log.info("Loaded %d communities (%s)", len(DATA["communities"]), DATA.get("loaded_at"))


# ---------- small storage ----------
def users():
    if os.path.exists(USERS_FILE):
        with open(USERS_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_user(uid, **fields):
    u = users()
    rec = u.get(str(uid), {})
    rec.update(fields)
    u[str(uid)] = rec
    with open(USERS_FILE, "w", encoding="utf-8") as f:
        json.dump(u, f, ensure_ascii=False, indent=1)
    return rec


def get_user(uid):
    return users().get(str(uid), {})


def lang_of(uid):
    return get_user(uid).get("lang", "ar")


def is_admin(uid):
    return uid in ADMIN_IDS


def admin_only(fn):
    async def wrap(update: Update, ctx):
        if not is_admin(update.effective_user.id):
            return
        return await fn(update, ctx)
    return wrap


def save_lead(row):
    new = not os.path.exists(LEADS_FILE)
    with open(LEADS_FILE, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["date", "telegram_id", "username", "name", "phone", "budget", "purpose",
                        "community", "project", "language"])
        w.writerow(row)


# ---------- helpers ----------
def client_comms():
    return [(i, c) for i, c in enumerate(DATA["communities"]) if not c["agent_only"] and c["projects"]]


def wa_url(lang, project=""):
    text = t("wa_text", lang, p=project) if project else ""
    return f"https://wa.me/{WHATSAPP}" + (f"?text={quote(text)}" if text else "")


def main_menu_kb(uid):
    lang = lang_of(uid)
    sub = get_user(uid).get("subscribed")
    top = []
    rec = recent_projects(uid) if is_admin(uid) else []
    if rec:
        (ci, pi), name = rec[0]
        top.append([B(f"📌 كمّل على: {name}", callback_data=f"p:{ci}:{pi}")])
        if len(rec) > 1:
            top.append([B("🕘 آخر المشاريع", callback_data="recent")])
    if is_admin(uid):
        top.append([B(f"🏘 مخزوني ({inventory.count()})", callback_data="inv")])
    return KB(top + [
        [B(t("btn_comms", lang), callback_data="comms")],
        [B(t("btn_search", lang), callback_data="search")],
        [B(t("btn_sub_off" if sub else "btn_sub_on", lang), callback_data="sub")],
        [B(t("btn_whatsapp", lang), url=wa_url(lang))],
        [B(t("btn_lang", lang), callback_data="chlang")],
    ])


def lang_kb():
    return KB([[B("العربية 🇦🇪", callback_data="lang:ar"), B("English 🇬🇧", callback_data="lang:en"),
                B("Türkçe 🇹🇷", callback_data="lang:tr")]])


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def search(q):
    q = norm(q)
    if not q:
        return []
    hits = []
    for ci, c in enumerate(DATA["communities"]):
        if c["agent_only"]:
            continue
        cname = norm(c["name"])
        for pi, p in enumerate(c["projects"]):
            pname = norm(p["name"])
            if q in pname:
                hits.append((0 if pname.startswith(q) else 1, ci, pi))
            elif q in cname:
                hits.append((2, ci, pi))
    hits.sort()
    return [(ci, pi) for _, ci, pi in hits[:12]]


async def edit_or_send(update: Update, text, kb=None):
    if update.callback_query:
        await update.callback_query.answer()
        try:
            await update.callback_query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML,
                                                          disable_web_page_preview=True)
            return
        except Exception:
            pass
    await update.effective_chat.send_message(text, reply_markup=kb, parse_mode=ParseMode.HTML,
                                             disable_web_page_preview=True)


# ---------- client flow ----------
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    save_user(u.id, name_tg=u.full_name, username=u.username or "", first_seen=get_user(u.id).get(
        "first_seen", time.strftime("%Y-%m-%d %H:%M")))
    # deep link: t.me/YourBot?start=p_3_12 opens a project directly (use it in reels / stories)
    if ctx.args and ctx.args[0].startswith("p_"):
        try:
            _, ci, pi = ctx.args[0].split("_")
            ci, pi = int(ci), int(pi)
            DATA["communities"][ci]["projects"][pi]
            if get_user(u.id).get("lang"):
                return await show_project(update, ctx, ci, pi)
            ctx.user_data["pending_project"] = (ci, pi)
        except Exception:
            pass
    if get_user(u.id).get("lang") and not ctx.args:
        return await menu(update, ctx)
    await update.effective_chat.send_message(t("choose_lang", "ar") + "\n" + t("choose_lang", "en"),
                                             reply_markup=lang_kb())


async def set_lang(update: Update, ctx):
    lang = update.callback_query.data.split(":")[1]
    save_user(update.effective_user.id, lang=lang)
    pending = ctx.user_data.pop("pending_project", None)
    if pending:
        return await show_project(update, ctx, *pending)
    await edit_or_send(update, t("welcome", lang), main_menu_kb(update.effective_user.id))


async def choose_lang(update: Update, ctx):
    await edit_or_send(update, t("choose_lang", lang_of(update.effective_user.id)), lang_kb())


async def menu(update: Update, ctx):
    uid = update.effective_user.id
    await edit_or_send(update, t("welcome", lang_of(uid)), main_menu_kb(uid))


async def comms(update: Update, ctx):
    lang = lang_of(update.effective_user.id)
    rows, row = [], []
    for i, c in client_comms():
        row.append(B(f"{c['name']} ({len(c['projects'])})", callback_data=f"c:{i}:0"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([B(t("btn_menu", lang), callback_data="menu")])
    await edit_or_send(update, t("comms_title", lang), KB(rows))


async def community(update: Update, ctx):
    lang = lang_of(update.effective_user.id)
    _, ci, page = update.callback_query.data.split(":")
    ci, page = int(ci), int(page)
    c = DATA["communities"][ci]
    items = c["projects"][page * PAGE:(page + 1) * PAGE]
    rows, row = [], []
    for k, p in enumerate(items):
        row.append(B(p["name"], callback_data=f"p:{ci}:{page * PAGE + k}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if (page + 1) * PAGE < len(c["projects"]):
        rows.append([B(t("btn_more", lang), callback_data=f"c:{ci}:{page + 1}")])
    rows.append([B(t("btn_back", lang), callback_data="comms"), B(t("btn_menu", lang), callback_data="menu")])
    await edit_or_send(update, t("projects_title", lang, c=c["name"], n=len(c["projects"])), KB(rows))


async def project_cb(update: Update, ctx):
    _, ci, pi = update.callback_query.data.split(":")
    await show_project(update, ctx, int(ci), int(pi))


async def show_project(update: Update, ctx, ci, pi):
    uid = update.effective_user.id
    lang = lang_of(uid)
    c = DATA["communities"][ci]
    p = c["projects"][pi]
    text = t("project_card", lang, p=p["name"], c=c["name"], l=", ".join(p["langs"]) or "English")
    remember_project(uid, ci, pi)
    rows = []
    if is_admin(uid):
        text += f"\n\n🔗 Deep link: <code>?start=p_{ci}_{pi}</code>\n📂 <b>ملفات المشروع</b> 👇"
        rows += await folder_rows(p["url"], ci, pi)
        rows.append([B("🌐 افتح الباكج على دروب بوكس", url=p["url"])])
    rows += [
        [B(t("btn_get", lang), callback_data=f"lead:{ci}:{pi}")],
        [B(t("btn_whatsapp", lang), url=wa_url(lang, p["name"]))],
        [B(t("btn_back", lang), callback_data=f"c:{ci}:{pi // PAGE}"), B(t("btn_menu", lang), callback_data="menu")],
    ]
    await edit_or_send(update, text, KB(rows))


# ---------- project files (agent pack folders) ----------
NODES_FILE = os.path.join(DATA_DIR, "nodes.json")
MAX_SEND = 48 * 1024 * 1024
ICONS = [("brochure", "📘"), ("fact", "📋"), ("payment", "💳"), ("floor", "📐"), ("plan", "📐"),
         ("map", "🗺"), ("master", "🗺"), ("image", "🖼"), ("render", "🖼"), ("photo", "🖼"),
         ("video", "🎬"), ("mood", "🎨"), ("one", "📄"), ("price", "💰"), ("view", "🏙")]
FILE_ICONS = [(".pdf", "📕"), (".mp4", "🎬"), (".mov", "🎬"), (".jpg", "🖼"), (".jpeg", "🖼"),
              (".png", "🖼"), (".zip", "🗜"), (".xls", "📊"), (".doc", "📝")]


def _load_nodes():
    try:
        with open(NODES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


NODES = _load_nodes()   # short id -> {"href", "name", "is_dir", "bytes", "parent", "ci", "pi"}
_node_ids = {v["href"]: k for k, v in NODES.items()}


def node_id(href, **meta):
    nid = _node_ids.get(href)
    if nid:
        NODES[nid].update(meta)
        return nid
    nid = format(len(NODES) + 1, "x")
    _node_ids[href] = nid
    NODES[nid] = dict(href=href, **meta)
    try:
        with open(NODES_FILE, "w", encoding="utf-8") as f:
            json.dump(NODES, f, ensure_ascii=False)
    except Exception as e:
        log.warning("could not save nodes: %s", e)
    return nid


def item_label(item, short=False):
    name = item["name"]
    low = name.lower()
    if item["is_dir"]:
        icon = next((i for k, i in ICONS if k in low), "📁")
        return f"{icon} {name}"
    icon = next((i for k, i in FILE_ICONS if low.endswith(k)), "📄")
    return f"{icon} {name} · {dropbox_list.human_size(item['bytes'])}"


async def list_items(href):
    try:
        return await asyncio.to_thread(dropbox_list.list_folder, href)
    except Exception as e:
        log.warning("dropbox listing failed for %s: %s", href, e)
        return None


def _pair(buttons):
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


async def folder_rows(href, ci, pi, parent=None, dirs_only=False, current=None):
    items = await list_items(href)
    if items is None:
        return [[B("⚠️ ما قدرت أفتح المجلد – افتحه من دروب بوكس", url=href)]]
    dirs, files = [], []
    for it in items[:40]:
        if dirs_only and not it["is_dir"]:
            continue
        nid = node_id(it["href"], name=it["name"], is_dir=it["is_dir"], bytes=it["bytes"],
                      parent=parent, ci=ci, pi=pi)
        label = item_label(it)
        if it["is_dir"]:
            if nid == current:
                label = "✅ " + it["name"]
            dirs.append(B(label[:60], callback_data="d:" + nid))
        else:
            files.append([B(label[:60], callback_data="x:" + nid)])
    return files + _pair(dirs)


async def project_tabs(ci, pi, current=None):
    """The project's top-level folders as tabs, so you can jump between them from anywhere."""
    p = DATA["communities"][ci]["projects"][pi]
    return await folder_rows(p["url"], ci, pi, dirs_only=True, current=current)


def nav_row(ci, pi, back=None):
    row = []
    if back:
        row.append(B("⬅️ رجوع", callback_data=back))
    row.append(B("🏢 المشروع", callback_data=f"p:{ci}:{pi}"))
    row.append(B("🏠 القائمة", callback_data="menu"))
    return row


def top_folder(nid):
    """Walk up to the project's top-level folder this node sits in."""
    while nid and NODES.get(nid, {}).get("parent"):
        nid = NODES[nid]["parent"]
    return nid


async def folder_view(nid):
    node = NODES[nid]
    ci, pi = node["ci"], node["pi"]
    c = DATA["communities"][ci]
    p = c["projects"][pi]
    rows = await folder_rows(node["href"], ci, pi, parent=nid)
    rows.append([B("🗜 نزّل المجلد كامل (ZIP)", url=dropbox_list.direct(node["href"]))])
    tabs = await project_tabs(ci, pi, current=top_folder(nid))
    if tabs:
        rows.append([B("──── مجلدات المشروع ────", callback_data="noop")])
        rows += tabs
    rows.append(nav_row(ci, pi, f"d:{node['parent']}" if node.get("parent") else None))
    text = (f"🏢 <b>{p['name']}</b> – {c['name']}\n📂 <b>{node['name']}</b>\n\n"
            "اضغط على أي ملف وببعتلك ياه هون، بتقدر تعمله Forward للعميل مباشرة 👇")
    return text, KB(rows)


def _valid(node):
    try:
        DATA["communities"][node["ci"]]["projects"][node["pi"]]
        return True
    except Exception:
        return False


async def open_folder(update: Update, ctx):
    uid = update.effective_user.id
    if not is_admin(uid):
        return await update.callback_query.answer()
    nid = update.callback_query.data.split(":")[1]
    node = NODES.get(nid)
    if not node or not _valid(node):
        await update.callback_query.answer("افتح المشروع من جديد 🙏", show_alert=True)
        return
    remember_project(uid, node["ci"], node["pi"])
    text, kb = await folder_view(nid)
    await edit_or_send(update, text, kb)


def _download(url):
    r = requests.get(url, timeout=180, headers={"User-Agent": dropbox_list.UA})
    r.raise_for_status()
    return r.content


async def send_file(update: Update, ctx):
    uid = update.effective_user.id
    if not is_admin(uid):
        return await update.callback_query.answer()
    node = NODES.get(update.callback_query.data.split(":")[1])
    if not node or not _valid(node):
        await update.callback_query.answer("افتح المشروع من جديد 🙏", show_alert=True)
        return
    ci, pi = node["ci"], node["pi"]
    p = DATA["communities"][ci]["projects"][pi]
    parent = node.get("parent")
    folder_name = NODES[parent]["name"] if parent in NODES else ""
    # tabs under the file: stay inside the same project
    rows = await project_tabs(ci, pi, current=top_folder(parent) if parent else None)
    rows.append(nav_row(ci, pi, f"d:{parent}" if parent else None))
    kb = KB(rows)
    caption = f"🏢 {p['name']}" + (f" · 📂 {folder_name}" if folder_name else "")
    url = dropbox_list.direct(node["href"])
    size = dropbox_list.human_size(node.get("bytes") or 0)
    if (node.get("bytes") or 0) > MAX_SEND:
        await update.callback_query.answer()
        rows.insert(0, [B("⬇️ تحميل الملف", url=url)])
        await update.effective_chat.send_message(
            f"📦 <b>{node['name']}</b> ({size})\n{caption}\n\nالملف أكبر من حد تيليجرام (50MB)، نزّله من الزر 👇",
            parse_mode=ParseMode.HTML, reply_markup=KB(rows))
        return
    await update.callback_query.answer("⏳ عم نزّل الملف…")
    note = await update.effective_chat.send_message(f"⏳ عم بجهّز <b>{node['name']}</b> ({size})…",
                                                    parse_mode=ParseMode.HTML)
    try:
        data = await asyncio.to_thread(_download, url)
        await update.effective_chat.send_document(io.BytesIO(data), filename=node["name"], caption=caption,
                                                  reply_markup=kb, read_timeout=300, write_timeout=300)
        await note.delete()
    except Exception as e:
        log.warning("send file failed %s: %s", node["name"], e)
        rows.insert(0, [B("⬇️ تحميل الملف", url=url)])
        await note.edit_text(f"ما زبط الإرسال، نزّله من الزر 👇\n{caption}", reply_markup=KB(rows))


async def noop(update: Update, ctx):
    await update.callback_query.answer()


# ---------- remember the project you're working on ----------
def remember_project(uid, ci, pi):
    c = DATA["communities"][ci]
    key = {"c": c["name"], "p": c["projects"][pi]["name"]}
    recent = [r for r in get_user(uid).get("recent", []) if r != key]
    save_user(uid, recent=[key] + recent[:5])


def find_project(key):
    for ci, c in enumerate(DATA["communities"]):
        if c["name"] == key.get("c"):
            for pi, p in enumerate(c["projects"]):
                if p["name"] == key.get("p"):
                    return ci, pi
    return None


def recent_projects(uid):
    out = []
    for key in get_user(uid).get("recent", []):
        hit = find_project(key)
        if hit:
            out.append((hit, key["p"]))
    return out


async def show_recent(update: Update, ctx):
    uid = update.effective_user.id
    rows = [[B(f"📌 {name}", callback_data=f"p:{ci}:{pi}")] for (ci, pi), name in recent_projects(uid)]
    rows.append([B("🏠 القائمة", callback_data="menu")])
    await edit_or_send(update, "🕘 آخر المشاريع اللي فتحتها 👇", KB(rows))


async def cmd_last(update: Update, ctx):
    rec = recent_projects(update.effective_user.id)
    if not rec:
        return await update.message.reply_text("لسا ما فتحت أي مشروع. اكتب اسم المشروع 🔎")
    (ci, pi), _ = rec[0]
    await show_project(update, ctx, ci, pi)


@admin_only
async def cmd_update(update: Update, ctx):
    await update.message.reply_text("🔄 عم حدّث البوت لآخر نسخة… ارجع بعد دقيقة واكتب /start")
    log.info("restart requested by admin to pull the latest version")
    await asyncio.sleep(1)
    os._exit(1)  # Railway restarts the service, which reinstalls the latest code from GitHub


async def search_prompt(update: Update, ctx):
    await edit_or_send(update, t("search_prompt", lang_of(update.effective_user.id)))


async def free_text(update: Update, ctx):
    uid = update.effective_user.id
    if not get_user(uid).get("lang"):
        return await start(update, ctx)
    lang = lang_of(uid)
    hits = search(update.message.text)
    inv_rows = inventory.search_rows(update.message.text) if is_admin(uid) else []
    if inv_rows and not hits:
        inv_rows.append([B(t("btn_menu", lang), callback_data="menu")])
        return await update.message.reply_text("🏘 من مخزونك 👇", reply_markup=KB(inv_rows))
    if not hits:
        return await update.message.reply_text(t("search_none", lang), reply_markup=main_menu_kb(uid))
    rows = [[B(f"{DATA['communities'][ci]['projects'][pi]['name']} · {DATA['communities'][ci]['name']}",
               callback_data=f"p:{ci}:{pi}")] for ci, pi in hits]
    rows = inv_rows + rows
    rows.append([B(t("btn_menu", lang), callback_data="menu")])
    await update.message.reply_text(t("search_found", lang), reply_markup=KB(rows))


async def toggle_sub(update: Update, ctx):
    uid = update.effective_user.id
    new = not get_user(uid).get("subscribed")
    save_user(uid, subscribed=new)
    await update.callback_query.answer(t("sub_on" if new else "sub_off", lang_of(uid)), show_alert=True)
    await update.callback_query.edit_message_reply_markup(main_menu_kb(uid))


# ---------- lead capture ----------
async def lead_start(update: Update, ctx):
    uid = update.effective_user.id
    lang = lang_of(uid)
    _, ci, pi = update.callback_query.data.split(":")
    ctx.user_data["lead"] = {"ci": int(ci), "pi": int(pi)}
    await update.callback_query.answer()
    rec = get_user(uid)
    if rec.get("lead_name") and rec.get("lead_phone"):
        # returning client: don't ask again, just ask budget for this project
        ctx.user_data["lead"].update(name=rec["lead_name"], phone=rec["lead_phone"])
        return await ask_budget(update, ctx)
    await update.effective_chat.send_message(t("ask_name", lang))
    return NAME


async def got_name(update: Update, ctx):
    lang = lang_of(update.effective_user.id)
    ctx.user_data["lead"]["name"] = update.message.text.strip()[:80]
    kb = ReplyKeyboardMarkup([[KeyboardButton(t("btn_share_phone", lang), request_contact=True)]],
                             resize_keyboard=True, one_time_keyboard=True)
    await update.message.reply_text(t("ask_phone", lang), reply_markup=kb)
    return PHONE


async def got_phone(update: Update, ctx):
    lang = lang_of(update.effective_user.id)
    if update.message.contact:
        phone = update.message.contact.phone_number
    else:
        phone = re.sub(r"[^\d+]", "", update.message.text or "")
        if len(re.sub(r"\D", "", phone)) < 8:
            await update.message.reply_text(t("bad_phone", lang))
            return PHONE
    if phone.startswith("+"):
        phone = phone[1:]
    phone = re.sub(r"\D", "", phone)
    if phone.startswith("00"):
        phone = phone[2:]
    elif phone.startswith("0"):
        phone = "971" + phone[1:]  # local UAE number like 05x
    phone = "+" + phone
    ctx.user_data["lead"]["phone"] = phone
    await update.message.reply_text("👍", reply_markup=ReplyKeyboardRemove())
    return await ask_budget(update, ctx)


async def ask_budget(update: Update, ctx):
    lang = lang_of(update.effective_user.id)
    kb = KB([[B(b, callback_data=f"b:{i}")] for i, b in enumerate(BUDGETS)])
    await update.effective_chat.send_message(t("ask_budget", lang), reply_markup=kb)
    return BUDGET


async def got_budget(update: Update, ctx):
    lang = lang_of(update.effective_user.id)
    await update.callback_query.answer()
    ctx.user_data["lead"]["budget"] = BUDGETS[int(update.callback_query.data.split(":")[1])]
    kb = KB([[B(t("p_invest", lang), callback_data="u:invest"), B(t("p_live", lang), callback_data="u:live")],
             [B(t("p_both", lang), callback_data="u:both")]])
    await update.callback_query.edit_message_text(t("ask_purpose", lang), reply_markup=kb)
    return PURPOSE


async def got_purpose(update: Update, ctx):
    u = update.effective_user
    lang = lang_of(u.id)
    await update.callback_query.answer()
    lead = ctx.user_data.pop("lead", {})
    lead["purpose"] = update.callback_query.data.split(":")[1]
    c = DATA["communities"][lead["ci"]]
    p = c["projects"][lead["pi"]]
    rec = get_user(u.id)
    repeat = bool(rec.get("lead_name"))
    save_user(u.id, lead_name=lead["name"], lead_phone=lead["phone"])
    save_lead([time.strftime("%Y-%m-%d %H:%M"), u.id, u.username or "", lead["name"], lead["phone"],
               lead["budget"], lead["purpose"], c["name"], p["name"], lang])

    kb = KB([[B(t("btn_whatsapp", lang), url=wa_url(lang, p["name"]))],
             [B(t("btn_menu", lang), callback_data="menu")]])
    text = t("done", lang, p=p["name"])
    if SHARE_PACK_WITH_CLIENTS:
        text += f"\n\n{t('pack_link', lang)}\n{p['url']}"
    await update.callback_query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML,
                                                  disable_web_page_preview=True)

    # notify the agent
    digits = re.sub(r"\D", "", lead["phone"])
    if digits.startswith("00"):
        digits = digits[2:]
    msg = (f"{'🔥 عميل راجع' if repeat else '🆕 ليد جديد'} – إعمار\n\n"
           f"👤 {lead['name']}  (@{u.username or '—'})\n📱 {lead['phone']}\n"
           f"💰 {lead['budget']}\n🎯 {lead['purpose']}\n🌐 {lang}\n"
           f"🏢 <b>{p['name']}</b> – {c['name']}")
    akb = KB([[B("💬 WhatsApp", url=f"https://wa.me/{digits}"),
               B("✉️ Telegram", url=f"tg://user?id={u.id}")],
              [B("📂 ملفات المشروع", callback_data=f"p:{lead['ci']}:{lead['pi']}")]])
    for aid in ADMIN_IDS:
        try:
            await ctx.bot.send_message(aid, msg, reply_markup=akb, parse_mode=ParseMode.HTML,
                                       disable_web_page_preview=True)
        except Exception as e:
            log.warning("could not notify admin %s: %s", aid, e)
    return ConversationHandler.END


async def cancel(update: Update, ctx):
    ctx.user_data.pop("lead", None)
    uid = update.effective_user.id
    await update.effective_chat.send_message(t("cancelled", lang_of(uid)), reply_markup=ReplyKeyboardRemove())
    await update.effective_chat.send_message(t("welcome", lang_of(uid)), reply_markup=main_menu_kb(uid),
                                             parse_mode=ParseMode.HTML)
    return ConversationHandler.END


# ---------- admin ----------


@admin_only
async def cmd_pack(update: Update, ctx):
    q = norm(" ".join(ctx.args))
    out = []
    for c in DATA["communities"]:
        for item in c["projects"] + c["media"]:
            if not q or q in norm(item["name"]) or q in norm(c["name"]):
                out.append(f"• <b>{item['name']}</b> – {c['name']}\n{item['url']}")
    if not out:
        return await update.message.reply_text("ما في نتيجة.")
    for i in range(0, min(len(out), 60), 15):
        await update.message.reply_text("\n\n".join(out[i:i + 15]), parse_mode=ParseMode.HTML,
                                        disable_web_page_preview=True)


@admin_only
async def cmd_leads(update: Update, ctx):
    if not os.path.exists(LEADS_FILE):
        return await update.message.reply_text("لسا ما في ليدز.")
    await update.message.reply_document(open(LEADS_FILE, "rb"), filename="emaar_leads.csv")


@admin_only
async def cmd_broadcast(update: Update, ctx):
    text = update.message.text.split(" ", 1)[1].strip() if " " in update.message.text else ""
    if not text:
        return await update.message.reply_text("اكتب: /broadcast نص الرسالة")
    sent = 0
    for uid, rec in users().items():
        if rec.get("subscribed"):
            try:
                await ctx.bot.send_message(int(uid), text, parse_mode=ParseMode.HTML)
                sent += 1
            except Exception:
                pass
    await update.message.reply_text(f"✅ انبعتت لـ {sent} مشترك.")


@admin_only
async def cmd_reload(update: Update, ctx):
    try:
        reload_data(force=True)
        n = sum(len(c["projects"]) for c in DATA["communities"])
        await update.message.reply_text(f"✅ تحدّث: {len(DATA['communities'])} تاب، {n} مشروع ({DATA['loaded_at']})")
    except Exception as e:
        await update.message.reply_text(f"❌ ما قدرت أحدّث: {e}")


@admin_only
async def cmd_stats(update: Update, ctx):
    u = users()
    leads = 0
    if os.path.exists(LEADS_FILE):
        leads = max(0, sum(1 for _ in open(LEADS_FILE, encoding="utf-8-sig")) - 1)
    subs = sum(1 for r in u.values() if r.get("subscribed"))
    await update.message.reply_text(f"👥 مستخدمين: {len(u)}\n🔔 مشتركين بالتنبيهات: {subs}\n📩 ليدز: {leads}")


async def cmd_myid(update: Update, ctx):
    await update.message.reply_text(f"Your Telegram ID: <code>{update.effective_user.id}</code>",
                                    parse_mode=ParseMode.HTML)


async def refresh_job(ctx):
    try:
        reload_data(force=True)
    except Exception as e:
        log.warning("daily refresh failed: %s", e)


def build_app():
    async def post_init(app):
        base = [BotCommand("start", "ابدأ | Start"), BotCommand("menu", "القائمة | Menu"),
                BotCommand("cancel", "إلغاء | Cancel")]
        admin = base + [BotCommand("last", "📌 آخر مشروع اشتغلت عليه"), BotCommand("inv", "🏘 مخزوني"),
                        BotCommand("pack", "🔑 روابط الباكجات"), BotCommand("leads", "📩 ملف الليدز"),
                        BotCommand("broadcast", "📣 رسالة للمشتركين"), BotCommand("stats", "📊 أرقام"),
                        BotCommand("reload", "♻️ تحديث بيانات إعمار"), BotCommand("update", "🔄 تحديث البوت")]
        try:
            await app.bot.set_my_commands(base)
            for aid in ADMIN_IDS:
                await app.bot.set_my_commands(admin, scope=BotCommandScopeChat(aid))
        except Exception as e:
            log.warning("set commands failed: %s", e)

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    lead_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(lead_start, pattern=r"^lead:")],
        states={
            NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_name)],
            PHONE: [MessageHandler((filters.TEXT | filters.CONTACT) & ~filters.COMMAND, got_phone)],
            BUDGET: [CallbackQueryHandler(got_budget, pattern=r"^b:")],
            PURPOSE: [CallbackQueryHandler(got_purpose, pattern=r"^u:")],
        },
        fallbacks=[CommandHandler(["cancel", "start"], cancel)],
        conversation_timeout=1800,
        per_message=False,
    )
    app.add_handler(lead_conv)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("pack", cmd_pack))
    app.add_handler(CommandHandler("leads", cmd_leads))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CommandHandler("reload", cmd_reload))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CallbackQueryHandler(set_lang, pattern=r"^lang:"))
    app.add_handler(CallbackQueryHandler(choose_lang, pattern=r"^chlang$"))
    app.add_handler(CallbackQueryHandler(menu, pattern=r"^menu$"))
    app.add_handler(CallbackQueryHandler(comms, pattern=r"^comms$"))
    app.add_handler(CallbackQueryHandler(community, pattern=r"^c:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(project_cb, pattern=r"^p:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(open_folder, pattern=r"^d:[0-9a-f]+$"))
    app.add_handler(CallbackQueryHandler(send_file, pattern=r"^x:[0-9a-f]+$"))
    app.add_handler(CallbackQueryHandler(show_recent, pattern=r"^recent$"))
    app.add_handler(CallbackQueryHandler(noop, pattern=r"^noop$"))
    app.add_handler(CommandHandler("last", cmd_last))
    inventory.setup(app, is_admin=is_admin, edit_or_send=edit_or_send, data_dir=DATA_DIR, whatsapp=WHATSAPP)
    app.add_handler(CommandHandler("update", cmd_update))
    app.add_handler(CommandHandler("inv", inventory.show_inventory))
    app.add_handler(CallbackQueryHandler(search_prompt, pattern=r"^search$"))
    app.add_handler(CallbackQueryHandler(toggle_sub, pattern=r"^sub$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, free_text))
    if app.job_queue:
        app.job_queue.run_repeating(refresh_job, interval=12 * 3600, first=12 * 3600)
    return app


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is missing — put it in the .env file (see README).")
    if not SHEET_URL:
        raise SystemExit("SHEET_URL is missing.")
    reload_data()
    build_app().run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
