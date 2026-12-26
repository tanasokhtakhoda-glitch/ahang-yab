import asyncio
import html
import os
import re
import time
import traceback
from pathlib import Path
from typing import Optional

import httpx

import db

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
try:
    OWNER_ID = int(os.getenv("OWNER_ID", "").strip())
except ValueError:
    OWNER_ID = 0

try:
    BOT_ID = int(BOT_TOKEN.split(":")[0])
except ValueError:
    BOT_ID = 0

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
TG_MAX = 20 * 1024 * 1024  # محدودیت تلگرام برای دانلود فایل توسط ربات
TOTAL_TIMEOUT = 75  # حداکثر زمان یک شناسایی
BROADCAST_DELAY = 0.05  # فاصله بین پیام‌های همگانی (حدود ۲۰ پیام در ثانیه)

_FA = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_EN = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_bulk_running = False
_joined_cache = {}  # (کاربر، کانال) -> زمان انقضای نتیجه‌ی «عضو است»
_alerted = {}  # کانال -> آخرین زمان هشدار به مالک
JOIN_CACHE_SECONDS = 60
ALERT_EVERY_SECONDS = 6 * 3600


def log(*args):
    print("[bot]", *args, flush=True)


def fa(n) -> str:
    """عدد را با ارقام فارسی و جداکننده‌ی هزارگان برمی‌گرداند."""
    return f"{int(n):,}".replace(",", "٬").translate(_FA)


# ---------- ارتباط با تلگرام ----------

async def tg(method: str, payload: dict = None, timeout: int = 30) -> dict:
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(f"{TG_API}/{method}", json=payload or {})
        data = r.json()
        if not data.get("ok"):
            log(method, "failed:", str(data)[:300])
        return data
    except Exception as e:
        log(method, "error:", repr(e))
        return {"ok": False}


async def send_message(chat_id, text, reply_to=None, markup=None):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_to:
        payload["reply_to_message_id"] = reply_to
        payload["allow_sending_without_reply"] = True
    if markup:
        payload["reply_markup"] = markup
    return await tg("sendMessage", payload)


async def edit_message(chat_id, message_id, text, markup=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if markup:
        payload["reply_markup"] = markup
    return await tg("editMessageText", payload)


async def setup_webhook():
    # Prefer the durable Supabase Edge Function endpoint. Fall back to the
    # original Render endpoint when TELEGRAM_WEBHOOK_URL is not configured.
    webhook_url = os.getenv("TELEGRAM_WEBHOOK_URL", "").strip()
    if not webhook_url:
        base = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
        webhook_url = f"{base}/telegram/webhook" if base else ""
    log(f"database={'on' if db.ENABLED else 'off'}, owner={'set' if OWNER_ID else 'MISSING'}")
    if not (BOT_TOKEN and WEBHOOK_SECRET and webhook_url):
        log("telegram bot disabled (BOT_TOKEN / WEBHOOK_SECRET / webhook URL missing)")
        return
    data = await tg(
        "setWebhook",
        {
            "url": webhook_url,
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": ["message", "callback_query", "my_chat_member"],
            "max_connections": 40,
            "drop_pending_updates": False,
        },
        timeout=20,
    )
    log("setWebhook:", data)
    if db.ENABLED:
        await db.cleanup_updates()


# ---------- ابزارهای کمکی ----------

def parse_uid(text) -> Optional[int]:
    t = (text or "").strip().translate(_EN)
    if t.isdigit() and len(t) <= 15:
        return int(t)
    return None


def parse_int(text) -> Optional[int]:
    """عدد صحیح (حتی منفی، مثل شناسه‌ی کانال) را برمی‌گرداند."""
    t = (text or "").strip().translate(_EN)
    if re.fullmatch(r"-?\d{1,20}", t):
        return int(t)
    return None


def full_name(row) -> str:
    row = row or {}
    return " ".join(x for x in [row.get("first_name"), row.get("last_name")] if x).strip()


def display_name(row) -> str:
    row = row or {}
    parts = []
    name = full_name(row)
    if name:
        parts.append(html.escape(name))
    if row.get("username"):
        parts.append("@" + html.escape(row["username"]))
    return " ".join(parts) or "بدون نام"


async def is_admin(user_id) -> bool:
    if not user_id:
        return False
    if OWNER_ID and user_id == OWNER_ID:
        return True
    if not db.ENABLED:
        return False
    return user_id in await db.admin_ids()


# ---------- منوها ----------

MENU_TEXT = "⚙️ <b>تنظیمات مدیریت</b>\n\nیک گزینه را انتخاب کنید:"
DB_OFF_TEXT = (
    "⚠️ اتصال به پایگاه داده برقرار نیست.\n"
    "متغیرهای SUPABASE_URL و SUPABASE_SECRET_KEY را در رندر بررسی کنید."
)
DB_FAIL_TEXT = "⚠️ ارتباط با پایگاه داده شکست خورد. لاگ رندر را ببینید."
NOT_STARTED_TEXT = "⚠️ این شناسه ربات را استارت نکرده است."
SETTINGS_BUTTON = {"inline_keyboard": [[{"text": "⚙️ تنظیمات", "callback_data": "adm:menu"}]]}


def btn(text, data) -> dict:
    return {"text": text, "callback_data": data}


def back_markup(target="adm:menu", label="🔙 بازگشت") -> dict:
    return {"inline_keyboard": [[btn(label, target)]]}


def menu_markup(is_owner: bool) -> dict:
    rows = [
        [btn("📊 آمار کاربران", "adm:users"), btn("🎵 آمار شناسایی", "adm:songs")],
        [btn("📢 پیام همگانی", "adm:bcm")],
        [btn("🚫 مسدودسازی کاربران", "adm:bans")],
        [btn("🔒 جویین اجباری", "adm:jc")],
        [btn("🛠 حالت تعمیر", "adm:mt")],
    ]
    if is_owner:
        rows.append([btn("👮 مدیریت مدیران", "adm:admins")])
    return {"inline_keyboard": rows}


BANS_TEXT = (
    "🚫 <b>مسدودسازی کاربران</b>\n\n"
    "کاربر مسدودشده نمی‌تواند از ربات استفاده کند.\n"
    "برای مسدود یا آزاد کردن، شناسه‌ی عددی تلگرام او را می‌فرستید."
)


def bans_markup() -> dict:
    return {
        "inline_keyboard": [
            [btn("🚫 مسدود کردن", "adm:ban"), btn("✅ آزاد کردن", "adm:unban")],
            [btn("📋 فهرست مسدودها", "adm:banlist")],
            [btn("🔙 بازگشت", "adm:menu")],
        ]
    }


# ---------- آمار ----------

async def users_stats_text() -> str:
    if not db.ENABLED:
        return DB_OFF_TEXT
    try:
        s = await db.user_stats()
    except Exception as e:
        log("user_stats error:", repr(e))
        return DB_FAIL_TEXT
    return (
        "📊 <b>آمار کاربران</b>\n\n"
        f"👥 کل کاربران: <b>{fa(s['total'])}</b>\n"
        f"✅ فعال (ربات را مسدود نکرده‌اند): <b>{fa(s['active'])}</b>\n"
        f"🚫 مسدودکننده‌ی ربات: <b>{fa(s['blocked'])}</b>\n\n"
        f"🆕 جدید امروز: <b>{fa(s['new_today'])}</b>\n"
        f"🆕 جدید در ۷ روز اخیر: <b>{fa(s['new_week'])}</b>\n"
        f"🔥 فعال در ۲۴ ساعت اخیر: <b>{fa(s['active_day'])}</b>"
    )


async def songs_stats_text() -> str:
    if not db.ENABLED:
        return DB_OFF_TEXT
    try:
        s = await db.song_stats()
    except Exception as e:
        log("song_stats error:", repr(e))
        return DB_FAIL_TEXT
    return (
        "🎵 <b>آمار شناسایی آهنگ</b>\n\n"
        f"🔢 کل شناسایی‌های موفق: <b>{fa(s['total'])}</b>\n"
        f"📅 امروز: <b>{fa(s['today'])}</b>\n"
        f"🗓 ۷ روز اخیر: <b>{fa(s['week'])}</b>"
    )


# ---------- نمایش فهرست مدیران و مسدودها ----------

async def admins_view():
    rows = await db.list_admins()
    lines = ["👮 <b>مدیران ربات</b>", "", f"👑 مالک: <code>{OWNER_ID}</code>", ""]
    buttons = []
    if not rows:
        lines.append("هنوز مدیر دیگری اضافه نشده است.")
    for i, row in enumerate(rows, 1):
        u = row.get("users") or {}
        lines.append(f"{fa(i)}. {display_name(u)} — <code>{row['telegram_id']}</code>")
        short = (full_name(u) or str(row["telegram_id"]))[:18]
        buttons.append([btn(f"🗑 حذف {short}", f"adm:rm:{row['telegram_id']}")])
    buttons.append([btn("➕ افزودن مدیر", "adm:addadm")])
    buttons.append([btn("🔙 بازگشت", "adm:menu")])
    return "\n".join(lines), {"inline_keyboard": buttons}


async def banlist_view():
    rows = await db.list_banned()
    if not rows:
        return "📋 هیچ کاربری مسدود نیست.", back_markup("adm:bans")
    lines = ["📋 <b>کاربران مسدود</b>", ""]
    for i, row in enumerate(rows, 1):
        lines.append(f"{fa(i)}. {display_name(row)} — <code>{row['telegram_id']}</code>")
    return "\n".join(lines), back_markup("adm:bans")


# ---------- پرسیدن ورودی از مدیر ----------

PROMPTS = {
    "addadm": (
        "➕ <b>افزودن مدیر</b>\n\n"
        "شناسه‌ی عددی تلگرام شخص را بفرستید. او باید قبلاً ربات را استارت کرده باشد.\n"
        "برای لغو /cancel را بزنید.",
        "adm:admins",
    ),
    "ban": (
        "🚫 <b>مسدود کردن کاربر</b>\n\n"
        "شناسه‌ی عددی تلگرام کاربر را بفرستید.\nبرای لغو /cancel را بزنید.",
        "adm:bans",
    ),
    "unban": (
        "✅ <b>آزاد کردن کاربر</b>\n\n"
        "شناسه‌ی عددی تلگرام کاربر را بفرستید.\nبرای لغو /cancel را بزنید.",
        "adm:bans",
    ),
    "jcadd": (
        "🔒 <b>افزودن کانال اجباری</b>\n\n"
        "ابتدا ربات را در کانال «مدیر» کنید (برای کانال خصوصی، اجازه‌ی دعوت از طریق لینک هم بدهید).\n\n"
        "بعد یکی از این دو کار را بکنید:\n"
        "۱. یک پیام از کانال را برای ربات فوروارد کنید.\n"
        "۲. اگر فوروارد ممکن نیست، نام کاربری کانال (مثل @mychannel) "
        "یا شناسه‌ی عددی آن (مثل -1001234567890) را بفرستید.\n\n"
        "برای لغو /cancel را بزنید.",
        "adm:jc",
    ),
    "bc": (
        "📢 <b>پیام همگانی</b>\n\n"
        "پیامی را که می‌خواهید برای همه‌ی کاربران ارسال شود بفرستید.\n"
        "متن، عکس، ویدیو، فایل یا پیام فورواردشده، همه پذیرفته می‌شود.\n"
        "قبل از ارسال، پیش‌نمایش و دکمه‌ی تأیید نشان داده می‌شود.\n"
        "برای لغو /cancel را بزنید.",
        "adm:bcm",
    ),
    "bcp": (
        "📌 <b>ارسال و پین کردن</b>\n\n"
        "پیامی را که می‌خواهید برای همه‌ی کاربران ارسال و در بالای گفتگوی ربات آن‌ها پین شود بفرستید.\n"
        "متن، عکس، ویدیو یا فایل پذیرفته می‌شود.\n"
        "قبل از ارسال، پیش‌نمایش و دکمه‌ی تأیید نشان داده می‌شود.\n"
        "برای لغو /cancel را بزنید.",
        "adm:bcm",
    ),
}


async def ask(uid, chat_id, message_id, state):
    text, cancel_target = PROMPTS[state]
    await db.set_state(uid, state)
    await edit_message(chat_id, message_id, text, back_markup(cancel_target, "❌ انصراف"))# ---------- پیام همگانی و پین ----------

BCM_TEXT = "📢 <b>پیام همگانی</b>\n\nیک گزینه را انتخاب کنید:"
BUSY_TEXT = "⏳ یک عملیات همگانی (ارسال یا برداشتن پین) در حال انجام است. تا پایان آن صبر کنید."

CONFIRM_MARKUP = {
    "inline_keyboard": [
        [btn("✅ تأیید ارسال", "adm:bcyes")],
        [btn("❌ انصراف", "adm:bcm")],
    ]
}


def bcm_markup() -> dict:
    return {
        "inline_keyboard": [
            [btn("📢 ارسال پیام همگانی", "adm:bc")],
            [btn("📌 ارسال و پین کردن", "adm:bcp")],
            [btn("📋 پیام‌های پین‌شده", "adm:pins")],
            [btn("🔙 بازگشت", "adm:menu")],
        ]
    }


def message_label(msg: dict) -> str:
    """یک عنوان کوتاه برای شناسایی پیام در فهرست پین‌ها."""
    text = (msg.get("text") or msg.get("caption") or "").strip().replace("\n", " ")
    kind = ""
    if msg.get("photo"):
        kind = "🖼 عکس"
    elif msg.get("video"):
        kind = "🎬 ویدیو"
    elif msg.get("audio"):
        kind = "🎵 آهنگ"
    elif msg.get("voice"):
        kind = "🎙 صوت"
    elif msg.get("document"):
        kind = "📎 فایل"
    if len(text) > 40:
        text = text[:40] + "…"
    label = f"{kind}: {text}" if kind and text else (kind or text or "پیام")
    return label[:100]


async def prepare_broadcast(msg: dict, uid, chat_id, pin: bool = False):
    mid = msg["message_id"]
    try:
        n = await db.count("users", is_blocked="eq.false", is_banned="eq.false")
    except Exception as e:
        log("count recipients error:", repr(e))
        await send_message(chat_id, DB_FAIL_TEXT)
        return
    if n == 0:
        await db.clear_state(uid)
        await send_message(chat_id, "کاربری برای ارسال وجود ندارد.", markup=SETTINGS_BUTTON)
        return
    # پیش‌نمایش: همان پیام برای خود مدیر کپی می‌شود
    await tg("copyMessage", {"chat_id": chat_id, "from_chat_id": chat_id, "message_id": mid})
    await db.set_state(
        uid, "bc_confirm",
        {"chat_id": chat_id, "message_id": mid, "count": n, "pin": pin, "label": message_label(msg)},
    )
    extra = " و در بالای گفتگوی آن‌ها پین" if pin else ""
    await send_message(
        chat_id,
        f"👆 پیش‌نمایش بالا برای <b>{fa(n)}</b> کاربر ارسال{extra} می‌شود.\nتأیید می‌کنید؟",
        markup=CONFIRM_MARKUP,
    )


async def api_call(client, method: str, payload: dict) -> dict:
    """یک درخواست به تلگرام می‌زند و اگر محدودیت سرعت (۴۲۹) خورد کمی صبر و دوباره تلاش می‌کند."""
    for _ in range(3):
        try:
            r = await client.post(f"{TG_API}/{method}", json=payload)
            data = r.json()
        except Exception as e:
            log(method, "error:", repr(e))
            return {"ok": False, "error_code": 0}
        if data.get("ok") or data.get("error_code") != 429:
            return data
        wait = (data.get("parameters") or {}).get("retry_after", 3)
        await asyncio.sleep(min(wait + 1, 30))
    return {"ok": False, "error_code": 429}


async def copy_one(client, to_chat, from_chat, message_id):
    """نتیجه: (ok یا blocked یا error، شناسه‌ی پیام جدید)"""
    data = await api_call(
        client, "copyMessage",
        {"chat_id": to_chat, "from_chat_id": from_chat, "message_id": message_id},
    )
    if data.get("ok"):
        return "ok", (data.get("result") or {}).get("message_id")
    if data.get("error_code") == 403:  # کاربر ربات را مسدود کرده
        return "blocked", None
    return "error", None


async def pin_one(client, chat_id, message_id) -> bool:
    data = await api_call(
        client, "pinChatMessage",
        {"chat_id": chat_id, "message_id": message_id, "disable_notification": True},
    )
    return bool(data.get("ok"))


async def unpin_one(client, chat_id, message_id) -> str:
    data = await api_call(
        client, "unpinChatMessage", {"chat_id": chat_id, "message_id": message_id}
    )
    if data.get("ok"):
        return "ok"
    code = data.get("error_code")
    if code == 400 and "not found" in str(data.get("description") or "").lower():
        return "ok"  # قبلاً برداشته شده یا پیام پاک شده
    if code == 403:
        return "blocked"
    return "error"


async def run_broadcast(admin_chat, from_chat, message_id, pin_id=None):
    global _bulk_running
    _bulk_running = True
    sent = blocked = failed = pinned = 0
    total = 0
    buffer = []
    try:
        ids = await db.recipient_ids()
        total = len(ids)
        async with httpx.AsyncClient(timeout=30) as client:
            for uid in ids:
                res, new_mid = await copy_one(client, uid, from_chat, message_id)
                if res == "ok":
                    sent += 1
                    if pin_id and new_mid and await pin_one(client, uid, new_mid):
                        pinned += 1
                        buffer.append((uid, new_mid))
                        if len(buffer) >= 200:
                            await db.add_deliveries(pin_id, buffer)
                            buffer = []
                elif res == "blocked":
                    blocked += 1
                    try:
                        await db.set_blocked(uid, True)
                    except Exception as e:
                        log("set_blocked error:", repr(e))
                else:
                    failed += 1
                await asyncio.sleep(BROADCAST_DELAY)
    except Exception as e:
        log("broadcast error:", repr(e))
        traceback.print_exc()
    finally:
        _bulk_running = False
        if pin_id and buffer:
            try:
                await db.add_deliveries(pin_id, buffer)
            except Exception as e:
                log("add_deliveries error:", repr(e))
    pin_line = f"\n📌 پین‌شده: <b>{fa(pinned)}</b>" if pin_id else ""
    await send_message(
        admin_chat,
        "📢 <b>گزارش پیام همگانی</b>\n\n"
        f"👥 کل گیرندگان: <b>{fa(total)}</b>\n"
        f"✅ ارسال موفق: <b>{fa(sent)}</b>{pin_line}\n"
        f"🚫 مسدودکننده‌ی ربات: <b>{fa(blocked)}</b>\n"
        f"⚠️ خطا: <b>{fa(failed)}</b>",
        markup=SETTINGS_BUTTON,
    )


async def run_unpin(admin_chat, pin_ids: list):
    global _bulk_running
    _bulk_running = True
    ok = blocked = failed = 0
    done_pins = 0
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            for pid in pin_ids:
                for uid, mid in await db.pin_deliveries(pid):
                    res = await unpin_one(client, uid, mid)
                    if res == "ok":
                        ok += 1
                    elif res == "blocked":
                        blocked += 1
                    else:
                        failed += 1
                    await asyncio.sleep(BROADCAST_DELAY)
                await db.delete_pin(pid)
                done_pins += 1
    except Exception as e:
        log("unpin error:", repr(e))
        traceback.print_exc()
    finally:
        _bulk_running = False
    await send_message(
        admin_chat,
        "📍 <b>گزارش برداشتن پین</b>\n\n"
        f"📌 پیام‌های پردازش‌شده: <b>{fa(done_pins)}</b>\n"
        f"✅ برداشته شد: <b>{fa(ok)}</b>\n"
        f"🚫 مسدودکننده‌ی ربات: <b>{fa(blocked)}</b>\n"
        f"⚠️ خطا: <b>{fa(failed)}</b>",
        markup=SETTINGS_BUTTON,
    )


async def start_unpin(chat_id, message_id, pin_ids: list):
    if _bulk_running:
        await edit_message(chat_id, message_id, BUSY_TEXT, back_markup("adm:pins"))
        return
    await edit_message(
        chat_id, message_id,
        "📍 برداشتن پین شروع شد. گزارش پایان کار برایتان فرستاده می‌شود.",
    )
    await run_unpin(chat_id, pin_ids)


async def pins_view():
    pins = await db.list_pins()
    lines = ["📌 <b>پیام‌های پین‌شده</b>", ""]
    buttons = []
    if not pins:
        lines.append("هیچ پیام پین‌شده‌ای ثبت نشده است.")
    else:
        counts = await asyncio.gather(*(db.count_deliveries(p["id"]) for p in pins))
        for i, (p, n) in enumerate(zip(pins, counts), 1):
            lines.append(f"{fa(i)}. {html.escape(p.get('label') or '')} — در گفتگوی <b>{fa(n)}</b> کاربر")
            short = (p.get("label") or "پیام")[:16]
            buttons.append([btn(f"📍 برداشتن پین «{short}»", f"adm:unpin:{p['id']}")])
        buttons.append([btn("🧹 برداشتن همه‌ی پین‌ها", "adm:unpinall")])
    buttons.append([btn("🔙 بازگشت", "adm:bcm")])
    return "\n".join(lines), {"inline_keyboard": buttons}


async def confirm_broadcast(uid, chat_id, message_id):
    st = None
    try:
        st = await db.get_state(uid)
    except Exception as e:
        log("get_state error:", repr(e))
    if not st or st.get("state") != "bc_confirm":
        await edit_message(
            chat_id, message_id,
            "⌛ این درخواست منقضی شده است. دوباره از بخش «پیام همگانی» شروع کنید.",
            back_markup("adm:bcm"),
        )
        return
    if _bulk_running:
        await edit_message(chat_id, message_id, BUSY_TEXT, back_markup("adm:bcm"))
        return
    data = st.get("data") or {}
    pin_id = None
    if data.get("pin"):
        try:
            pin_id = await db.create_pin(data.get("label") or "پیام", uid)
        except Exception as e:
            log("create_pin error:", repr(e))
            await edit_message(
                chat_id, message_id,
                "⚠️ ثبت پین در پایگاه داده شکست خورد. مطمئن شوید SQL جدول‌های پین را اجرا کرده‌اید.",
                back_markup("adm:bcm"),
            )
            return
    try:
        await db.clear_state(uid)
    except Exception as e:
        log("clear_state error:", repr(e))
    await edit_message(
        chat_id, message_id,
        "📤 ارسال شروع شد. گزارش پایان کار برایتان فرستاده می‌شود.",
    )
    await run_broadcast(chat_id, data.get("chat_id"), data.get("message_id"), pin_id)


# ---------- حالت تعمیر ----------

MAINTENANCE_USER_TEXT = "🛠 ربات در حال تعمیر است. لطفاً کمی بعد دوباره امتحان کنید."


async def maintenance_on() -> bool:
    if not db.ENABLED:
        return False
    try:
        return bool(await db.get_setting("maintenance", False))
    except Exception as e:
        log("maintenance check error:", repr(e))
        return False  # اگر خوانده نشد، ربات را قفل نمی‌کنیم


async def maintenance_view(prefix: str = ""):
    on = bool(await db.get_setting("maintenance", False))
    status = "🔴 روشن" if on else "🟢 خاموش"
    text = (
        prefix
        + "🛠 <b>حالت تعمیر</b>\n\n"
        f"وضعیت فعلی: <b>{status}</b>\n\n"
        "وقتی روشن باشد، کاربران عادی فقط پیام «ربات در حال تعمیر است» را می‌بینند "
        "و نمی‌توانند از ربات استفاده کنند. مدیران همچنان دسترسی کامل دارند.\n"
        "برنامه‌ی وب تحت تأثیر قرار نمی‌گیرد."
    )
    toggle = btn("🟢 خاموش کردن", "adm:mtoff") if on else btn("🔴 روشن کردن", "adm:mton")
    return text, {"inline_keyboard": [[toggle], [btn("🔙 بازگشت", "adm:menu")]]}


# ---------- ورودی‌های مدیر (پاسخ به سؤال‌های ربات) ----------

async def handle_admin_input(msg: dict, uid, chat_id, st: dict) -> bool:
    """اگر پیام پاسخ یک مرحله بود پردازش می‌کند و True برمی‌گرداند."""
    state = st.get("state")
    text = (msg.get("text") or "").strip()

    if text in ("/cancel", "انصراف"):
        await db.clear_state(uid)
        await send_message(chat_id, "لغو شد.", markup=SETTINGS_BUTTON)
        return True

    if state in ("bc", "bcp"):
        await prepare_broadcast(msg, uid, chat_id, pin=(state == "bcp"))
        return True

    if state == "jcadd":
        await handle_channel_input(msg, uid, chat_id)
        return True

    if state in ("addadm", "ban", "unban"):
        target = parse_uid(text)
        if target is None:
            await send_message(chat_id, "⚠️ شناسه نامعتبر است. فقط عدد بفرستید یا /cancel را بزنید.")
            return True
        await db.clear_state(uid)

        row = await db.get_user(target)
        if state == "addadm":
            if OWNER_ID and target == OWNER_ID:
                await send_message(chat_id, "مالک ربات همیشه مدیر است.", markup=back_markup("adm:admins"))
            elif not row:
                await send_message(chat_id, NOT_STARTED_TEXT, markup=back_markup("adm:admins"))
            elif target in await db.admin_ids():
                await send_message(chat_id, "این کاربر از قبل مدیر است.", markup=back_markup("adm:admins"))
            else:
                await db.add_admin(target, uid)
                await send_message(
                    chat_id,
                    f"✅ {display_name(row)} (<code>{target}</code>) به مدیران اضافه شد.",
                    markup=back_markup("adm:admins"),
                )
                await send_message(
                    target,
                    "👮 شما به‌عنوان مدیر ربات اضافه شدید.\nبرای دیدن تنظیمات /settings را بزنید.",
                    markup=SETTINGS_BUTTON,
                )
            return True

        # مسدود / آزاد کردن
        if state == "ban" and (target == OWNER_ID or target in await db.admin_ids()):
            await send_message(chat_id, "نمی‌توان مالک یا مدیر را مسدود کرد.", markup=back_markup("adm:bans"))
        elif not row:
            await send_message(chat_id, NOT_STARTED_TEXT, markup=back_markup("adm:bans"))
        else:
            await db.set_banned(target, state == "ban")
            verb = "مسدود شد" if state == "ban" else "آزاد شد"
            icon = "🚫" if state == "ban" else "✅"
            await send_message(
                chat_id,
                f"{icon} {display_name(row)} (<code>{target}</code>) {verb}.",
                markup=back_markup("adm:bans"),
            )
        return True

    return False# ---------- زبان کاربران (فارسی و آلمانی) ----------

T = {
    "fa": {
        "welcome": (
            "سلام! 👋\n"
            "یک پیام صوتی، فایل آهنگ (mp3) یا ویدیو برایم بفرستید تا نام آهنگ را پیدا کنم.\n\n"
            "نکته: اگر آهنگ از اول فایل شروع نمی‌شود، موقع فرستادن فایل در بخش توضیح (caption) "
            "ثانیه‌ی شروع را بنویسید. مثلاً 30 یا 1:20\n\n"
            "محدودیت: فایل‌ها تا ۲۰ مگابایت."
        ),
        "banned": "⛔ دسترسی شما به این ربات مسدود شده است.",
        "maintenance": "🛠 ربات در حال تعمیر است. لطفاً کمی بعد دوباره امتحان کنید.",
        "join_title": "🔒 <b>برای استفاده از ربات، ابتدا در کانال‌های زیر عضو شوید:</b>",
        "join_after": "بعد از عضویت، دکمه‌ی «عضو شدم» را بزنید.",
        "join_btn": "📢 عضویت در",
        "join_check_btn": "✅ عضو شدم، بررسی کن",
        "join_not_yet": "هنوز در همه‌ی کانال‌ها عضو نشده‌اید.",
        "join_ok": "✅ عضویت شما تأیید شد.",
        "processing": "در حال شناسایی… (ممکن است تا یک دقیقه طول بکشد)",
        "send_file": "لطفاً یک پیام صوتی، فایل آهنگ یا ویدیو بفرستید. راهنما: /help",
        "too_big": "این فایل بزرگ‌تر از ۲۰ مگابایت است. فایل کوچک‌تری بفرستید.",
        "file_fail": "فایل دریافت نشد. شاید بیش از ۲۰ مگابایت است.",
        "download_fail": "دریافت فایل از تلگرام شکست خورد. دوباره امتحان کنید.",
        "bad_audio": "این فایل صدا ندارد یا خوانده نشد. فایل دیگری امتحان کنید.",
        "timeout": "شناسایی بیش از حد طول کشید. کمی بعد دوباره امتحان کنید.",
        "not_found": "آهنگ پیدا نشد. از بخش دیگری از آهنگ (با نوشتن ثانیه‌ی شروع در توضیح فایل) امتحان کنید.",
        "yt": "▶️ یوتیوب",
        "sp": "🟢 اسپاتیفای",
        "copy": "📋 کپی نام آهنگ",
        "lang_btn": "🌐 زبان / Sprache",
    },
    "de": {
        "welcome": (
            "Hallo! 👋\n"
            "Schick mir eine Sprachnachricht, eine Musikdatei (mp3) oder ein Video, "
            "und ich finde den Songtitel.\n\n"
            "Tipp: Wenn der Song nicht am Anfang der Datei beginnt, schreib beim Senden "
            "die Startsekunde in die Beschriftung (Caption), z. B. 30 oder 1:20\n\n"
            "Limit: Dateien bis 20 MB."
        ),
        "banned": "⛔ Dein Zugang zu diesem Bot wurde gesperrt.",
        "maintenance": "🛠 Der Bot wird gerade gewartet. Bitte versuche es später noch einmal.",
        "join_title": "🔒 <b>Um den Bot zu nutzen, tritt zuerst diesen Kanälen bei:</b>",
        "join_after": "Tippe nach dem Beitritt auf „Ich bin beigetreten“.",
        "join_btn": "📢 Beitreten:",
        "join_check_btn": "✅ Ich bin beigetreten – prüfen",
        "join_not_yet": "Du bist noch nicht in allen Kanälen.",
        "join_ok": "✅ Deine Mitgliedschaft wurde bestätigt.",
        "processing": "Wird erkannt… (kann bis zu einer Minute dauern)",
        "send_file": "Bitte sende eine Sprachnachricht, eine Musikdatei oder ein Video. Hilfe: /help",
        "too_big": "Diese Datei ist größer als 20 MB. Sende bitte eine kleinere Datei.",
        "file_fail": "Die Datei konnte nicht abgerufen werden. Vielleicht ist sie größer als 20 MB.",
        "download_fail": "Der Download von Telegram ist fehlgeschlagen. Versuche es bitte erneut.",
        "bad_audio": "Diese Datei enthält keinen Ton oder konnte nicht gelesen werden. Versuche eine andere Datei.",
        "timeout": "Die Erkennung hat zu lange gedauert. Versuche es bitte später noch einmal.",
        "not_found": "Song nicht gefunden. Versuche eine andere Stelle des Songs (Startsekunde in die Beschriftung der Datei schreiben).",
        "yt": "▶️ YouTube",
        "sp": "🟢 Spotify",
        "copy": "📋 Songnamen kopieren",
        "lang_btn": "🌐 زبان / Sprache",
    },
}

CHOOSE_LANG_TEXT = "🌐 زبان خود را انتخاب کنید\nWähle deine Sprache"


def norm_lang(lang) -> str:
    return lang if lang in T else "fa"


def tr(lang, key: str) -> str:
    return T.get(lang, T["fa"]).get(key) or T["fa"][key]


def lang_markup() -> dict:
    return {
        "inline_keyboard": [
            [btn("🇮🇷 فارسی", "lang:fa"), btn("🇩🇪 Deutsch", "lang:de")]
        ]
    }


def welcome_markup(lang, admin: bool) -> dict:
    rows = [[btn(tr(lang, "lang_btn"), "lang:menu")]]
    if admin:
        rows.append([btn("⚙️ تنظیمات", "adm:menu")])
    return {"inline_keyboard": rows}


async def handle_lang_callback(cb: dict):
    uid = (cb.get("from") or {}).get("id")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")
    code = (cb.get("data") or "")[5:]
    await tg("answerCallbackQuery", {"callback_query_id": cb.get("id")})
    if not (uid and chat_id and message_id):
        return
    if code == "menu":
        await edit_message(chat_id, message_id, CHOOSE_LANG_TEXT, lang_markup())
        return
    if code not in T:
        return
    if db.ENABLED:
        try:
            await db.set_lang(uid, code)
        except Exception as e:
            log("set_lang error:", repr(e))
    admin = await is_admin(uid)
    await edit_message(chat_id, message_id, tr(code, "welcome"), welcome_markup(code, admin))


# ---------- جویین اجباری ----------

JOIN_OK = ("creator", "administrator", "member")


async def bot_is_admin(chat_id) -> bool:
    data = await tg("getChatMember", {"chat_id": chat_id, "user_id": BOT_ID})
    return bool(data.get("ok")) and (data.get("result") or {}).get("status") in ("creator", "administrator")


async def alert_owner(chan, reason: str):
    """به مالک خبر می‌دهد بررسی عضویت یک کانال کار نمی‌کند (حداکثر هر ۶ ساعت یک بار)."""
    key = chan["chat_id"]
    if not OWNER_ID or time.time() - _alerted.get(key, 0) < ALERT_EVERY_SECONDS:
        return
    _alerted[key] = time.time()
    await send_message(
        OWNER_ID,
        f"⚠️ بررسی عضویت در کانال «{html.escape(chan.get('title') or '')}» کار نمی‌کند.\n"
        "احتمالاً ربات از کانال حذف شده یا دیگر مدیر نیست.\n"
        "تا درست شدن آن، این کانال برای کاربران نادیده گرفته می‌شود.\n\n"
        f"جزئیات: {html.escape(reason[:150])}",
    )


async def is_member(uid, chan) -> bool:
    key = (uid, chan["chat_id"])
    if _joined_cache.get(key, 0) > time.time():
        return True
    data = await tg("getChatMember", {"chat_id": chan["chat_id"], "user_id": uid})
    if not data.get("ok"):
        await alert_owner(chan, str(data.get("description") or data))
        return True  # اگر بررسی ممکن نبود، کاربر را معطل نمی‌کنیم
    m = data.get("result") or {}
    st = m.get("status")
    ok = st in JOIN_OK or (st == "restricted" and bool(m.get("is_member")))
    if ok:
        if len(_joined_cache) > 5000:
            _joined_cache.clear()
        _joined_cache[key] = time.time() + JOIN_CACHE_SECONDS
    return ok


async def join_status(uid) -> list:
    """[(کانال، عضو است؟)] برای همه‌ی کانال‌های اجباری."""
    chans = await db.list_channels()
    if not chans:
        return []
    flags = await asyncio.gather(*(is_member(uid, c) for c in chans))
    return list(zip(chans, flags))


def join_text(status, lang="fa") -> str:
    lines = [tr(lang, "join_title"), ""]
    for chan, joined in status:
        lines.append(f"{'✅' if joined else '❌'} {html.escape(chan.get('title') or '')}")
    lines += ["", tr(lang, "join_after")]
    return "\n".join(lines)


def join_markup(status, lang="fa") -> dict:
    rows = []
    for chan, joined in status:
        if joined:
            continue
        link = chan.get("invite_link") or (
            f"https://t.me/{chan['username']}" if chan.get("username") else None
        )
        if link:
            rows.append([{"text": f"{tr(lang, 'join_btn')} {chan.get('title') or ''}"[:60], "url": link}])
    rows.append([btn(tr(lang, "join_check_btn"), "jc:chk")])
    return {"inline_keyboard": rows}


async def enforce_join(uid, chat_id, lang="fa") -> bool:
    """اگر کاربر در همه‌ی کانال‌ها عضو نبود پیام می‌فرستد و True برمی‌گرداند."""
    try:
        status = await join_status(uid)
    except Exception as e:
        log("join check error:", repr(e))
        return False
    if not status or all(j for _, j in status):
        return False
    await send_message(chat_id, join_text(status, lang), markup=join_markup(status, lang))
    return True


async def handle_join_check(cb: dict):
    uid = (cb.get("from") or {}).get("id")
    cb_id = cb.get("id")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")
    lang = "fa"
    if db.ENABLED and uid:
        try:
            lang = norm_lang(await db.get_lang(uid))
        except Exception as e:
            log("get_lang error:", repr(e))
    admin = await is_admin(uid)
    if not admin and await maintenance_on():
        await tg(
            "answerCallbackQuery",
            {"callback_query_id": cb_id, "text": tr(lang, "maintenance"), "show_alert": True},
        )
        return
    try:
        status = await join_status(uid) if db.ENABLED else []
    except Exception as e:
        log("join check error:", repr(e))
        status = []
    if status and not all(j for _, j in status):
        await tg(
            "answerCallbackQuery",
            {"callback_query_id": cb_id, "text": tr(lang, "join_not_yet"), "show_alert": True},
        )
        if chat_id and message_id:
            await edit_message(chat_id, message_id, join_text(status, lang), join_markup(status, lang))
        return
    await tg("answerCallbackQuery", {"callback_query_id": cb_id, "text": tr(lang, "join_ok")})
    if chat_id and message_id:
        await edit_message(
            chat_id, message_id,
            tr(lang, "join_ok") + "\n\n" + tr(lang, "welcome"),
            welcome_markup(lang, admin),
        )


# ---------- مدیریت کانال‌های اجباری (برای مدیران) ----------

async def jc_view():
    chans = await db.list_channels(use_cache=False)
    lines = ["🔒 <b>جویین اجباری</b>", ""]
    buttons = []
    if not chans:
        lines.append("هنوز کانالی اضافه نشده است. فعلاً همه می‌توانند بدون عضویت از ربات استفاده کنند.")
    else:
        flags = await asyncio.gather(*(bot_is_admin(c["chat_id"]) for c in chans))
        for i, (c, ok) in enumerate(zip(chans, flags), 1):
            un = f" @{html.escape(c['username'])}" if c.get("username") else ""
            mark = "✅" if ok else "⚠️ ربات مدیر نیست"
            lines.append(f"{fa(i)}. {html.escape(c.get('title') or '')}{un} — {mark}")
            short = (c.get("title") or str(c["chat_id"]))[:18]
            buttons.append([btn(f"🗑 حذف {short}", f"adm:jcrm:{c['chat_id']}")])
        lines += ["", "کاربران عادی باید در همه‌ی این کانال‌ها عضو باشند؛ مدیران معاف‌اند."]
    buttons.append([btn("➕ افزودن کانال", "adm:jcadd")])
    buttons.append([btn("🔙 بازگشت", "adm:menu")])
    return "\n".join(lines), {"inline_keyboard": buttons}


def channel_ref_from_message(msg: dict):
    """شناسه یا نام کاربری کانال را از پیام فورواردی یا متن بیرون می‌کشد."""
    fo = msg.get("forward_origin") or {}
    fc = msg.get("forward_from_chat") or (fo.get("chat") if fo.get("type") == "channel" else None)
    if fc and fc.get("id"):
        return fc["id"]
    text = (msg.get("text") or "").strip()
    m = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]{4,})", text)
    if m and m.group(1).lower() != "joinchat":
        return "@" + m.group(1)
    if re.fullmatch(r"@[A-Za-z0-9_]{4,}", text):
        return text
    n = parse_int(text)
    if n is not None and n < 0:
        return n
    return None


async def handle_channel_input(msg: dict, uid, chat_id):
    ref = channel_ref_from_message(msg)
    if ref is None:
        await send_message(
            chat_id,
            "⚠️ کانال شناخته نشد. یک پیام از کانال فوروارد کنید، یا نام کاربری (مثل @mychannel) "
            "یا شناسه‌ی عددی منفی آن را بفرستید.\nبرای لغو /cancel را بزنید.",
        )
        return
    data = await tg("getChat", {"chat_id": ref})
    if not data.get("ok"):
        await send_message(
            chat_id,
            "⚠️ این کانال پیدا نشد یا ربات به آن دسترسی ندارد. اول ربات را در کانال مدیر کنید "
            "و دوباره امتحان کنید.\nبرای لغو /cancel را بزنید.",
        )
        return
    info = data["result"]
    if info.get("type") not in ("channel", "supergroup", "group"):
        await send_message(chat_id, "⚠️ این شناسه مربوط به کانال یا گروه نیست.")
        return
    cid = info["id"]
    title = info.get("title") or str(cid)
    if not await bot_is_admin(cid):
        await send_message(
            chat_id,
            f"⚠️ ربات در «{html.escape(title)}» مدیر نیست. اول آن را مدیر کنید و دوباره بفرستید.\n"
            "برای لغو /cancel را بزنید.",
        )
        return
    username = info.get("username")
    link = f"https://t.me/{username}" if username else info.get("invite_link")
    if not link:
        r = await tg("createChatInviteLink", {"chat_id": cid, "name": "ahang-yab-bot"})
        link = (r.get("result") or {}).get("invite_link") if r.get("ok") else None
    if not link:
        await send_message(
            chat_id,
            "⚠️ لینک دعوت ساخته نشد. در کانال خصوصی به ربات اجازه‌ی «دعوت کاربران از طریق لینک» بدهید "
            "و دوباره بفرستید.\nبرای لغو /cancel را بزنید.",
        )
        return
    await db.add_channel(cid, title, username, link, uid)
    await db.clear_state(uid)
    await send_message(
        chat_id,
        f"✅ کانال «{html.escape(title)}» به جویین اجباری اضافه شد.",
        markup=back_markup("adm:jc"),
    )


# ---------- دکمه‌های منوی مدیریت ----------

OWNER_ONLY = ("admins", "addadm")


async def handle_callback(cb: dict):
    uid = (cb.get("from") or {}).get("id")
    cb_id = cb.get("id")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")
    data = cb.get("data") or ""

    async def answer(text=None, alert=False):
        payload = {"callback_query_id": cb_id}
        if text:
            payload.update({"text": text, "show_alert": alert})
        await tg("answerCallbackQuery", payload)

    if data == "jc:chk":
        await handle_join_check(cb)
        return
    if data.startswith("lang:"):
        await handle_lang_callback(cb)
        return
    if not data.startswith("adm:"):
        await answer()
        return
    if not await is_admin(uid):
        await answer("شما دسترسی ندارید.", True)
        return

    action = data[4:]
    is_owner = bool(OWNER_ID and uid == OWNER_ID)
    if (action in OWNER_ONLY or action.startswith(("rm:", "rmy:"))) and not is_owner:
        await answer("فقط مالک ربات به این بخش دسترسی دارد.", True)
        return

    await answer()
    if not chat_id or not message_id:
        return

    if action != "menu" and not db.ENABLED:
        await edit_message(chat_id, message_id, DB_OFF_TEXT, back_markup())
        return

    try:
        if action == "bcyes":
            await confirm_broadcast(uid, chat_id, message_id)
            return

        if db.ENABLED:
            await db.clear_state(uid)  # هر جابه‌جایی در منو، مرحله‌ی نیمه‌کاره را لغو می‌کند

        if action == "menu":
            text, markup = MENU_TEXT, menu_markup(is_owner)
        elif action == "users":
            text, markup = await users_stats_text(), back_markup()
        elif action == "songs":
            text, markup = await songs_stats_text(), back_markup()
        elif action == "bans":
            text, markup = BANS_TEXT, bans_markup()
        elif action == "banlist":
            text, markup = await banlist_view()
        elif action == "bcm":
            text, markup = BCM_TEXT, bcm_markup()
        elif action == "pins":
            text, markup = await pins_view()
        elif action.startswith("unpin:"):
            pid = parse_int(action[6:])
            pin = await db.get_pin(pid) if pid is not None else None
            if not pin:
                text, markup = "این پین دیگر وجود ندارد.", back_markup("adm:pins")
            else:
                text = f"📍 پین «{html.escape(pin.get('label') or '')}» از گفتگوی همه‌ی کاربران برداشته شود؟"
                markup = {
                    "inline_keyboard": [
                        [btn("✅ بله، برداشته شود", f"adm:unpiny:{pid}")],
                        [btn("❌ خیر", "adm:pins")],
                    ]
                }
        elif action.startswith("unpiny:"):
            pid = parse_int(action[7:])
            if pid is None:
                return
            await start_unpin(chat_id, message_id, [pid])
            return
        elif action == "unpinall":
            pins = await db.list_pins(100)
            if not pins:
                text, markup = "هیچ پیام پین‌شده‌ای ثبت نشده است.", back_markup("adm:pins")
            else:
                text = f"🧹 همه‌ی <b>{fa(len(pins))}</b> پیام پین‌شده از گفتگوی همه‌ی کاربران برداشته شود؟"
                markup = {
                    "inline_keyboard": [
                        [btn("✅ بله، همه برداشته شوند", "adm:unpinally")],
                        [btn("❌ خیر", "adm:pins")],
                    ]
                }
        elif action == "unpinally":
            pins = await db.list_pins(100)
            if not pins:
                text, markup = "هیچ پیام پین‌شده‌ای ثبت نشده است.", back_markup("adm:pins")
            else:
                await start_unpin(chat_id, message_id, [p["id"] for p in pins])
                return
        elif action == "mt":
            text, markup = await maintenance_view()
        elif action in ("mton", "mtoff"):
            await db.set_setting("maintenance", action == "mton")
            text, markup = await maintenance_view(
                "✅ حالت تعمیر روشن شد.\n\n" if action == "mton" else "✅ حالت تعمیر خاموش شد.\n\n"
            )
        elif action == "jc":
            text, markup = await jc_view()
        elif action.startswith("jcrm:"):
            cid = parse_int(action[5:])
            chans = await db.list_channels(use_cache=False)
            title = next((c.get("title") for c in chans if c["chat_id"] == cid), None) or str(cid)
            text = f"🗑 کانال «{html.escape(title)}» از جویین اجباری حذف شود؟"
            markup = {
                "inline_keyboard": [
                    [btn("✅ بله، حذف شود", f"adm:jcrmy:{cid}")],
                    [btn("❌ خیر", "adm:jc")],
                ]
            }
        elif action.startswith("jcrmy:"):
            cid = parse_int(action[6:])
            if cid is not None:
                await db.remove_channel(cid)
            text, markup = await jc_view()
            text = "✅ کانال حذف شد.\n\n" + text
        elif action in ("ban", "unban", "bc", "bcp", "addadm", "jcadd"):
            await ask(uid, chat_id, message_id, action)
            return
        elif action == "admins":
            text, markup = await admins_view()
        elif action.startswith("rm:"):
            target = parse_uid(action[3:])
            row = await db.get_user(target) if target else None
            text = f"🗑 مدیر {display_name(row)} (<code>{target}</code>) حذف شود؟"
            markup = {
                "inline_keyboard": [
                    [btn("✅ بله، حذف شود", f"adm:rmy:{target}")],
                    [btn("❌ خیر", "adm:admins")],
                ]
            }
        elif action.startswith("rmy:"):
            target = parse_uid(action[4:])
            if target:
                await db.remove_admin(target)
            text, markup = await admins_view()
            text = "✅ مدیر حذف شد.\n\n" + text
        else:
            return
    except Exception as e:
        log("callback error:", repr(e))
        traceback.print_exc()
        text, markup = DB_FAIL_TEXT, back_markup()
    await edit_message(chat_id, message_id, text, markup)# ---------- وضعیت مسدود کردن ربات توسط کاربر ----------

async def handle_my_chat_member(ev: dict):
    chat = ev.get("chat") or {}
    if chat.get("type") != "private" or not db.ENABLED:
        return
    status = (ev.get("new_chat_member") or {}).get("status")
    uid = chat.get("id")
    if not uid:
        return
    try:
        if status == "kicked":
            await db.set_blocked(uid, True)
        elif status == "member":
            await db.set_blocked(uid, False)
    except Exception as e:
        log("set_blocked error:", repr(e))


# ---------- پیام‌های کاربران ----------

def parse_start(text) -> float:
    t = (text or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٫", "0123456789."))
    try:
        if ":" in t:
            m, s = t.split(":", 1)
            return max(int(m) * 60 + float(s), 0)
        return max(float(t), 0)
    except Exception:
        return 0


def pick_file(msg: dict):
    """(file_id, size, suffix) برمی‌گرداند یا None."""
    if msg.get("voice"):
        v = msg["voice"]
        return v["file_id"], v.get("file_size", 0), ".ogg"
    if msg.get("audio"):
        a = msg["audio"]
        suffix = Path(a.get("file_name") or "").suffix or ".mp3"
        return a["file_id"], a.get("file_size", 0), suffix
    if msg.get("video"):
        v = msg["video"]
        return v["file_id"], v.get("file_size", 0), ".mp4"
    if msg.get("video_note"):
        v = msg["video_note"]
        return v["file_id"], v.get("file_size", 0), ".mp4"
    doc = msg.get("document")
    if doc and (doc.get("mime_type") or "").startswith(("audio/", "video/")):
        suffix = Path(doc.get("file_name") or "").suffix or ".bin"
        return doc["file_id"], doc.get("file_size", 0), suffix
    return None


def song_label(info: dict) -> str:
    return f"{info.get('artist') or ''} - {info.get('title') or ''}".strip(" -")


def result_text(info: dict) -> str:
    title = html.escape(info.get("title") or "")
    artist = html.escape(info.get("artist") or "")
    label = html.escape(song_label(info))
    return f"🎵 <b>{title}</b>\n👤 {artist}\n\n<code>{label}</code>"


def result_markups(info: dict, lang="fa") -> list:
    """ابتدا با دکمه‌ی کپی؛ اگر تلگرام نپذیرفت، بدون آن."""
    row = [
        {"text": tr(lang, "yt"), "url": info["youtube"]},
        {"text": tr(lang, "sp"), "url": info["spotify"]},
    ]
    basic = {"inline_keyboard": [row]}
    label = song_label(info)
    if not label:
        return [basic]
    full = {
        "inline_keyboard": [
            row,
            [{"text": tr(lang, "copy"), "copy_text": {"text": label[:256]}}],
        ]
    }
    return [full, basic]


async def send_result(chat_id, info: dict, reply_to=None, lang="fa"):
    """Send the recognition result; raise if Telegram rejects every delivery attempt."""
    caption = result_text(info)
    cover = info.get("cover")
    base = {"chat_id": chat_id, "parse_mode": "HTML"}
    if reply_to:
        base["reply_to_message_id"] = reply_to
        base["allow_sending_without_reply"] = True

    log("recognition result sending:", "chat_id=", chat_id, "title=", info.get("title"), "cover=", bool(cover))
    last_error = None
    for attempt, markup in enumerate(result_markups(info, lang), 1):
        if cover:
            data = await tg("sendPhoto", {**base, "photo": cover, "caption": caption, "reply_markup": markup})
            if data.get("ok"):
                sent_id = (data.get("result") or {}).get("message_id")
                log("recognition result delivered via photo:", "chat_id=", chat_id, "message_id=", sent_id)
                return
            last_error = data
            log("recognition sendPhoto attempt failed:", attempt, str(data)[:500])
        data = await tg(
            "sendMessage",
            {**base, "text": caption, "reply_markup": markup, "disable_web_page_preview": True},
        )
        if data.get("ok"):
            sent_id = (data.get("result") or {}).get("message_id")
            log("recognition result delivered via message:", "chat_id=", chat_id, "message_id=", sent_id)
            return
        last_error = data
        log("recognition sendMessage attempt failed:", attempt, str(data)[:500])
    log("recognition result delivery exhausted:", "chat_id=", chat_id, str(last_error)[:500])
    raise RuntimeError(f"Telegram could not deliver recognition result: {str(last_error)[:500]}")


async def handle_message(msg: dict, process, add_links):
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return
    user = msg.get("from") or {}
    uid = user.get("id")
    chat_id = chat["id"]
    mid = msg.get("message_id")

    # ثبت کاربر در پایگاه داده (و خواندن وضعیت مسدودیت و زبان)
    row = None
    if db.ENABLED and uid:
        try:
            row = await db.upsert_user(user)
        except Exception as e:
            log("upsert_user error:", repr(e))
    admin = await is_admin(uid)
    lang = norm_lang((row or {}).get("lang"))
    text = (msg.get("text") or "").strip()

    if row and row.get("is_banned") and not admin:
        await send_message(chat_id, tr(lang, "banned"))
        return

    # حالت تعمیر: فقط مدیران می‌توانند از ربات استفاده کنند
    if not admin and await maintenance_on():
        await send_message(chat_id, tr(lang, "maintenance"))
        return

    # کاربر جدید (هنوز زبان انتخاب نکرده): اول انتخاب زبان
    if text.startswith("/start") and row is not None and not row.get("lang"):
        await send_message(chat_id, CHOOSE_LANG_TEXT, markup=lang_markup())
        return

    # جویین اجباری: کاربران عادی باید در کانال‌های تعیین‌شده عضو باشند (مدیران معاف‌اند)
    if not admin and db.ENABLED and uid:
        if await enforce_join(uid, chat_id, lang):
            return

    # تغییر زبان
    if text.startswith("/language"):
        await send_message(chat_id, CHOOSE_LANG_TEXT, markup=lang_markup())
        return

    # دستورهای اصلی (مرحله‌ی نیمه‌کاره‌ی مدیر را هم لغو می‌کنند)
    if text.startswith(("/start", "/help", "/settings")) or (admin and text == "تنظیمات"):
        if admin and db.ENABLED:
            try:
                await db.clear_state(uid)
            except Exception as e:
                log("clear_state error:", repr(e))
        if text.startswith("/settings") or text == "تنظیمات":
            if admin:
                await send_message(
                    chat_id, MENU_TEXT,
                    markup=menu_markup(bool(OWNER_ID and uid == OWNER_ID)),
                )
            return
        await send_message(chat_id, tr(lang, "welcome"), markup=welcome_markup(lang, admin))
        return

    # اگر مدیر وسط یک مرحله است (مثلاً منتظر شناسه یا پیام همگانی)
    if admin and db.ENABLED:
        try:
            st = await db.get_state(uid)
            if st and await handle_admin_input(msg, uid, chat_id, st):
                return
        except Exception as e:
            log("admin input error:", repr(e))
            traceback.print_exc()
            await send_message(chat_id, DB_FAIL_TEXT)
            return

    picked = pick_file(msg)
    if not picked:
        await send_message(chat_id, tr(lang, "send_file"), mid)
        return

    file_id, size, suffix = picked
    if size and size > TG_MAX:
        await send_message(chat_id, tr(lang, "too_big"), mid)
        return

    start = parse_start(msg.get("caption"))
    await send_message(chat_id, tr(lang, "processing"), mid)

    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.get(f"{TG_API}/getFile", params={"file_id": file_id})
            data = r.json()
            if not data.get("ok"):
                log("getFile failed:", r.text[:300])
                await send_message(chat_id, tr(lang, "file_fail"), mid)
                return
            fr = await c.get(f"{TG_FILE}/{data['result']['file_path']}")
            raw = fr.content
    except Exception as e:
        log("download error:", repr(e))
        await send_message(chat_id, tr(lang, "download_fail"), mid)
        return

    log(f"file {len(raw)} bytes, suffix={suffix}, start={start}")
    try:
        info = await asyncio.wait_for(process(raw, suffix, start), timeout=TOTAL_TIMEOUT)
    except ValueError:
        await send_message(chat_id, tr(lang, "bad_audio"), mid)
        return
    except asyncio.TimeoutError:
        await send_message(chat_id, tr(lang, "timeout"), mid)
        return

    if not info:
        await send_message(chat_id, tr(lang, "not_found"), mid)
        return

    await send_result(chat_id, add_links(info), mid, lang)
    if db.ENABLED and uid:
        try:
            await db.log_recognition(uid, info.get("title"), info.get("artist"), info.get("source"))
        except Exception as e:
            log("log_recognition error:", repr(e))


# ---------- نقطه‌ی ورود ----------

async def handle_update(update: dict, process, add_links):
    """Process an update and propagate failures so the durable queue can retry."""
    try:
        if "my_chat_member" in update:
            await handle_my_chat_member(update["my_chat_member"])
        elif "callback_query" in update:
            await handle_callback(update["callback_query"])
        elif "message" in update:
            await handle_message(update["message"], process, add_links)
    except Exception as e:
        log("handle_update error:", repr(e))
        traceback.print_exc()
        raise