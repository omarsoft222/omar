"""Agent's own listings inventory (owner-direct units): import from CSV/XLSX, browse, media from Google Drive."""
import asyncio
import csv
import io
import json
import logging
import os
import re

from telegram import (InlineKeyboardButton as B, InlineKeyboardMarkup as KB, InputMediaPhoto, Update)
from telegram.constants import ParseMode
from telegram.ext import CallbackQueryHandler, MessageHandler, filters

import drive_list

log = logging.getLogger("emaar-bot.inventory")
H = {}  # helpers set by setup(): is_admin, edit_or_send, data_dir, whatsapp
PAGE = 20

# column names accepted in the import file (English header -> key)
COLS = {
    "ref": "ref", "purpose": "purpose", "owner": "owner", "owner phone": "owner_phone", "country": "country",
    "community": "community", "project / building": "project", "sub-area": "sub_area", "unit / plot": "unit",
    "developer": "developer", "type": "type", "bedrooms": "beds", "baths": "baths", "size (sqft)": "size",
    "furnishing": "furnishing", "sale price – furnished": "price_furn", "sale price – unfurnished": "price_unfurn",
    "currency": "currency", "rent / month": "rent_month", "rent / year": "rent_year",
    "rent / year after discount": "rent_year_disc", "payment": "payment",
    "commission from owner": "commission", "commission %": "commission", "status": "status",
    "current tenancy": "tenancy", "view": "view", "highlights": "highlights", "details": "details",
    "service charge": "service_charge", "photos & videos": "media", "location": "location", "source": "source",
}


def _file():
    return os.path.join(H.get("data_dir") or os.environ.get("DATA_DIR", "data"), "listings.json")


def load():
    try:
        with open(_file(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save(items):
    with open(_file(), "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)


def _num(v):
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except ValueError:
        return None


def money(v, cur="AED"):
    n = _num(v)
    return f"{cur} {n:,.0f}" if n else ""


def commission_text(v):
    n = _num(v)
    if n is None:
        return "❔ العمولة من المالك: غير محددة"
    if n < 1 and n > 0:  # stored as a fraction (0.01)
        n *= 100
    if n == 0:
        return "❌ لا يوجد عمولة من المالك"
    return f"✅ عمولة من المالك: {n:g}%"


def parse_rows(filename, content: bytes):
    if filename.lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(content), data_only=True)
        ws = wb["Listings"] if "Listings" in wb.sheetnames else wb.worksheets[0]
        rows = [[("" if c is None else c) for c in r] for r in ws.iter_rows(values_only=True)]
    else:
        text = content.decode("utf-8-sig", errors="replace")
        rows = list(csv.reader(io.StringIO(text)))
    header = [COLS.get(str(h).strip().lower()) for h in rows[0]]
    out = []
    for r in rows[1:]:
        item = {k: r[i] for i, k in enumerate(header) if k and i < len(r)}
        if str(item.get("ref", "")).strip():
            item["ref"] = str(item["ref"]).strip()
            out.append(item)
    return out


# ---------- views ----------
def card(it):
    cur = it.get("currency") or "AED"
    lines = [f"🏷 <b>{it['ref']}</b> · {it.get('purpose', '')}",
             f"🏢 <b>{it.get('project', '')}</b>",
             f"📍 {', '.join(x for x in [it.get('sub_area'), it.get('community')] if x)}"]
    if it.get("unit"):
        lines.append(f"🔑 Unit {it['unit']}")
    spec = " · ".join(x for x in [
        f"🛏 {it['beds']}" if it.get("beds") else "", f"🛁 {it['baths']}" if it.get("baths") else "",
        f"📐 {_num(it.get('size')):,.2f}".rstrip("0").rstrip(".") + " sqft" if _num(it.get("size")) else "",
        it.get("type", ""), it.get("furnishing", "")] if x)
    lines.append(spec)
    if money(it.get("price_furn"), cur):
        lines.append(f"💰 بيع مفروش: <b>{money(it['price_furn'], cur)}</b>")
    if money(it.get("price_unfurn"), cur):
        lines.append(f"💰 بيع غير مفروش: <b>{money(it['price_unfurn'], cur)}</b>")
    if _num(it.get("rent_month")) or _num(it.get("rent_year")):
        r = []
        if _num(it.get("rent_month")):
            r.append(f"{money(it['rent_month'], cur)}/شهر")
        if _num(it.get("rent_year")):
            r.append(f"{money(it['rent_year'], cur)}/سنة")
        if _num(it.get("rent_year_disc")):
            r.append(f"بعد الخصم {money(it['rent_year_disc'], cur)}/سنة")
        lines.append("🏠 <b>للإيجار:</b> " + " · ".join(r))
    lines.append(f"💳 {it.get('payment', '')}")
    lines.append(commission_text(it.get("commission")))
    lines.append(f"📌 {it.get('status', '')}" + (f" — {it['tenancy']}" if it.get("tenancy") else ""))
    if it.get("view"):
        lines.append(f"🌅 {it['view']}")
    if it.get("highlights"):
        lines.append(f"✨ {it['highlights']}")
    if it.get("details"):
        lines.append(f"ℹ️ {it['details']}")
    if it.get("service_charge"):
        lines.append(f"🧾 رسوم الخدمة: {it['service_charge']}")
    lines.append(f"\n👤 المالك: {it.get('owner', '')} · {it.get('owner_phone', '')}")
    return "\n".join(l for l in lines if l.strip())


def post_text(it):
    """Ready-to-share text: no owner details, only the agent's number."""
    cur = it.get("currency") or "AED"
    price = money(it.get("price_unfurn"), cur) or money(it.get("price_furn"), cur)
    parts = [f"🏢 {it.get('project', '')} – {it.get('community', '')}",
             " · ".join(x for x in [f"{it['beds']} BR" if it.get("beds") else "", it.get("type", ""),
                                    f"{_num(it.get('size')):,.0f} sqft" if _num(it.get('size')) else ""] if x),
             f"💰 {price}" if price else "",
             f"🏠 Rent: {money(it.get('rent_year'), cur)}/year" if _num(it.get("rent_year")) else "",
             f"✅ {it.get('status', '')} · {it.get('payment', '')}",
             f"🌅 {it['view']}" if it.get("view") else "",
             f"✨ {it['highlights']}" if it.get("highlights") else "",
             f"\n📞 +{H['whatsapp']}" if H.get("whatsapp") else ""]
    return "\n".join(p for p in parts if p)


def by_ref(ref):
    return next((x for x in load() if x["ref"] == ref), None)


def communities():
    groups = {}
    for it in load():
        groups.setdefault(it.get("community") or "Other", []).append(it)
    return groups


def listing_nav(ref):
    return [B("🏷 العقار", callback_data=f"iv:{ref}"), B("🏘 المخزون", callback_data="inv"),
            B("🏠 القائمة", callback_data="menu")]


def listing_kb(it):
    rows = []
    if drive_list.folder_id(it.get("media")):
        rows.append([B("🖼 الصور والفيديو والملفات", callback_data=f"gd:{it['ref']}:{drive_list.folder_id(it['media'])}")])
    if it.get("location"):
        rows.append([B("📍 الموقع على الخريطة", url=it["location"])])
    phone = re.sub(r"\D", "", str(it.get("owner_phone", "")))
    if phone:
        rows.append([B(f"💬 واتساب المالك ({it.get('owner', '')})", url=f"https://wa.me/{phone}")])
    rows.append([B("📋 نص جاهز للنشر", callback_data=f"ip:{it['ref']}")])
    rows.append([B("⬅️ رجوع", callback_data=f"ic:{it.get('community') or 'Other'}"[:64]),
                 B("🏠 القائمة", callback_data="menu")])
    return KB(rows)


def short(it):
    cur = it.get("currency") or "AED"
    p = _num(it.get("price_unfurn")) or _num(it.get("price_furn")) or 0
    price = f"{p / 1e6:.2f}M" if p >= 1e6 else f"{p / 1e3:.0f}K" if p else ""
    beds = it.get("beds") or ""
    rent = " 🏠" if _num(it.get("rent_month")) or _num(it.get("rent_year")) else ""
    return f"{it['ref']} · {it.get('project', '')} · {beds} · {cur} {price}{rent}"[:64]


async def admin_guard(update: Update):
    if not H["is_admin"](update.effective_user.id):
        if update.callback_query:
            await update.callback_query.answer()
        return False
    return True


async def show_inventory(update: Update, ctx):
    if not await admin_guard(update):
        return
    groups = communities()
    if not groups:
        return await H["edit_or_send"](update, "🏘 المخزون فاضي.\nابعتلي ملف العقارات (CSV أو Excel) هون وبستورده.",
                                       KB([[B("🏠 القائمة", callback_data="menu")]]))
    rows = [[B(f"{name} ({len(items)})", callback_data=f"ic:{name}"[:64])] for name, items in groups.items()]
    rows.append([B("🏠 القائمة", callback_data="menu")])
    total = sum(len(v) for v in groups.values())
    await H["edit_or_send"](update, f"🏘 <b>مخزوني</b> – {total} عقار\nاختار المنطقة، أو اكتب اسم المشروع أو الكود (مثلاً ABD-12) 👇",
                            KB(rows))


async def show_community(update: Update, ctx):
    if not await admin_guard(update):
        return
    name = update.callback_query.data[3:]
    items = [it for c, v in communities().items() if c[:61] == name for it in v]
    rows = [[B(short(it), callback_data=f"iv:{it['ref']}")] for it in items]
    rows.append([B("⬅️ رجوع", callback_data="inv"), B("🏠 القائمة", callback_data="menu")])
    await H["edit_or_send"](update, f"📍 <b>{name}</b> – {len(items)} عقار\n🏠 = متاح للإيجار", KB(rows))


async def show_listing(update: Update, ctx, ref=None):
    if not await admin_guard(update):
        return
    ref = ref or update.callback_query.data[3:]
    it = by_ref(ref)
    if not it:
        if update.callback_query:
            return await update.callback_query.answer("العقار مش موجود بالمخزون", show_alert=True)
        return
    await H["edit_or_send"](update, card(it), listing_kb(it))


async def send_post(update: Update, ctx):
    if not await admin_guard(update):
        return
    it = by_ref(update.callback_query.data[3:])
    await update.callback_query.answer()
    await update.effective_chat.send_message(post_text(it), reply_markup=KB([listing_nav(it["ref"])]))


# ---------- Google Drive media ----------
def _media_rows(ref, items, folder):
    rows = []
    images = [x for x in items if x["kind"] == "image"]
    if images:
        rows.append([B(f"📤 ابعت كل الصور ({len(images)})", callback_data=f"ga:{ref}:{folder}")])
    for x in items[:40]:
        icon = {"dir": "📁", "image": "🖼", "video": "🎬", "file": "📄"}[x["kind"]]
        cb = ("gd:" if x["is_dir"] else "gf:") + f"{ref}:{x['id']}"
        rows.append([B(f"{icon} {x['name']}"[:60], callback_data=cb)])
    rows.append([B("🌐 افتح المجلد على Google Drive", url=drive_list.view_url(folder, True))])
    rows.append(listing_nav(ref))
    return rows


async def open_drive_folder(update: Update, ctx):
    if not await admin_guard(update):
        return
    _, ref, folder = update.callback_query.data.split(":", 2)
    await update.callback_query.answer("⏳")
    try:
        items = await asyncio.to_thread(drive_list.list_folder, folder)
    except Exception as e:
        log.warning("drive listing failed %s: %s", folder, e)
        items = None
    it = by_ref(ref) or {"project": ref}
    if items is None:
        rows = [[B("🌐 افتح المجلد على Google Drive", url=drive_list.view_url(folder, True))], listing_nav(ref)]
        return await H["edit_or_send"](update, "⚠️ ما قدرت أفتح المجلد من هون، افتحه من الزر 👇", KB(rows))
    ctx.user_data.setdefault("drive_names", {}).update({x["id"]: x["name"] for x in items})
    text = (f"🏷 <b>{ref}</b> · {it.get('project', '')}\n🖼 الصور والفيديو والملفات ({len(items)})\n\n"
            "اضغط على أي ملف وببعتلك ياه هون، وبتعمله Forward للعميل 👇")
    await H["edit_or_send"](update, text, KB(_media_rows(ref, items, folder)))


async def _send_one(chat, fid, name, kb=None):
    data = await asyncio.to_thread(drive_list.download, fid)
    if data is None:
        await chat.send_message(f"📦 {name}\nالملف أكبر من حد تيليجرام (50MB):",
                                reply_markup=KB([[B("⬇️ افتح الملف", url=drive_list.view_url(fid))]] +
                                                (kb.inline_keyboard if kb else [])))
        return
    k = drive_list.kind(name)
    if k == "image" and len(data) < 10 * 1024 * 1024 and not name.lower().endswith(".heic"):
        await chat.send_photo(io.BytesIO(data), caption=name, reply_markup=kb, read_timeout=300, write_timeout=300)
    elif k == "video":
        await chat.send_video(io.BytesIO(data), caption=name, filename=name, supports_streaming=True,
                              reply_markup=kb, read_timeout=300, write_timeout=300)
    else:
        await chat.send_document(io.BytesIO(data), filename=name, reply_markup=kb, read_timeout=300, write_timeout=300)


def _after_kb(ref, folder=None):
    rows = []
    if folder:
        rows.append([B("📂 رجوع للملفات", callback_data=f"gd:{ref}:{folder}")])
    rows.append(listing_nav(ref))
    return KB(rows)


async def send_drive_file(update: Update, ctx):
    if not await admin_guard(update):
        return
    _, ref, fid = update.callback_query.data.split(":", 2)
    name = ctx.user_data.get("drive_names", {}).get(fid, "file")
    await update.callback_query.answer("⏳ عم نزّل الملف…")
    note = await update.effective_chat.send_message(f"⏳ عم بجهّز {name}…")
    it = by_ref(ref) or {}
    folder = drive_list.folder_id(it.get("media", ""))
    try:
        await _send_one(update.effective_chat, fid, name, _after_kb(ref, folder))
        await note.delete()
    except Exception as e:
        log.warning("drive send failed %s: %s", fid, e)
        await note.edit_text("ما زبط الإرسال، افتحه من الزر 👇",
                             reply_markup=KB([[B("⬇️ افتح الملف", url=drive_list.view_url(fid))]] +
                                             _after_kb(ref, folder).inline_keyboard))


async def send_all_images(update: Update, ctx):
    if not await admin_guard(update):
        return
    _, ref, folder = update.callback_query.data.split(":", 2)
    await update.callback_query.answer("⏳ عم جهّز الصور…")
    note = await update.effective_chat.send_message("⏳ عم نزّل الصور…")
    try:
        items = await asyncio.to_thread(drive_list.list_folder, folder)
        images = [x for x in items if x["kind"] == "image" and not x["name"].lower().endswith(".heic")]
        batch = []
        for x in images:
            data = await asyncio.to_thread(drive_list.download, x["id"])
            if data and len(data) < 10 * 1024 * 1024:
                batch.append(InputMediaPhoto(io.BytesIO(data)))
            if len(batch) == 10:
                await update.effective_chat.send_media_group(batch, read_timeout=300, write_timeout=300)
                batch = []
        if batch:
            await update.effective_chat.send_media_group(batch, read_timeout=300, write_timeout=300)
        await note.delete()
        it = by_ref(ref) or {}
        await update.effective_chat.send_message(f"✅ {len(images)} صورة · {ref} {it.get('project', '')}",
                                                 reply_markup=_after_kb(ref, folder))
    except Exception as e:
        log.warning("send all images failed %s: %s", folder, e)
        await note.edit_text("ما زبط الإرسال، افتح المجلد من الزر 👇",
                             reply_markup=KB([[B("🌐 افتح المجلد", url=drive_list.view_url(folder, True))],
                                              listing_nav(ref)]))


# ---------- import & search ----------
async def import_file(update: Update, ctx):
    if not H["is_admin"](update.effective_user.id):
        return
    doc = update.message.document
    if not doc.file_name.lower().endswith((".csv", ".xlsx", ".xlsm")):
        return
    f = await doc.get_file()
    content = bytes(await f.download_as_bytearray())
    try:
        new = parse_rows(doc.file_name, content)
    except Exception as e:
        return await update.message.reply_text(f"❌ ما قدرت أقرأ الملف: {e}")
    if not new:
        return await update.message.reply_text("❌ ما لقيت عقارات بالملف (لازم يكون فيه عمود Ref).")
    items = {x["ref"]: x for x in load()}
    added = sum(1 for x in new if x["ref"] not in items)
    for x in new:
        items[x["ref"]] = x
    save(list(items.values()))
    await update.message.reply_text(f"✅ تم الاستيراد: {len(new)} عقار ({added} جديد، {len(new) - added} تحدّث).\n"
                                    f"المجموع بالمخزون: {len(items)}",
                                    reply_markup=KB([[B("🏘 افتح المخزون", callback_data="inv")]]))


def search(q):
    q = q.strip().lower()
    if not q:
        return []
    out = []
    for it in load():
        hay = " ".join(str(it.get(k, "")) for k in ("ref", "project", "community", "sub_area", "developer")).lower()
        if q in hay:
            out.append(it)
    return out[:15]


def search_rows(q):
    return [[B("🏷 " + short(it), callback_data=f"iv:{it['ref']}")] for it in search(q)]


def count():
    return len(load())


def setup(app, **helpers):
    H.update(helpers)
    app.add_handler(CallbackQueryHandler(show_inventory, pattern=r"^inv$"))
    app.add_handler(CallbackQueryHandler(show_community, pattern=r"^ic:"))
    app.add_handler(CallbackQueryHandler(show_listing, pattern=r"^iv:"))
    app.add_handler(CallbackQueryHandler(send_post, pattern=r"^ip:"))
    app.add_handler(CallbackQueryHandler(open_drive_folder, pattern=r"^gd:"))
    app.add_handler(CallbackQueryHandler(send_drive_file, pattern=r"^gf:"))
    app.add_handler(CallbackQueryHandler(send_all_images, pattern=r"^ga:"))
    app.add_handler(MessageHandler(filters.Document.ALL, import_file))
