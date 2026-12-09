import asyncio
import json
import logging
import os

import httpx
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("smm-bot")


def env(name: str, default: str | None = None) -> str:
    v = os.getenv(name, default)
    if v is None or v.strip() == "":
        raise RuntimeError(f"Environment variable {name} সেট করা নেই")
    return v.strip()


# ================== Render-এ যা থাকবে ==================
BOT_TOKEN = env("BOT_TOKEN")
OWNER_ID = int(env("OWNER_ID"))
SMM_API_URL = env("SMM_API_URL")
SMM_API_KEY = env("SMM_API_KEY")
VIEWS_SERVICE_ID = int(env("VIEWS_SERVICE_ID"))
REACTIONS_SERVICE_ID = int(env("REACTIONS_SERVICE_ID"))

# নতুন চ্যানেলের শুরুর ডিফল্ট (পরে বটের ভেতর থেকে বদলানো যাবে)
DEFAULT_VIEWS_QTY = int(os.getenv("VIEWS_QTY", "100"))
DEFAULT_REACTIONS_QTY = int(os.getenv("REACTIONS_QTY", "10"))

STORE_FILE = os.getenv("STORE_FILE", "processed.json")
SETTINGS_FILE = os.getenv("SETTINGS_FILE", "settings.json")
PORT = int(os.getenv("PORT", "10000"))
MAX_CHANNELS = 10
MAX_QTY = 10_000_000


# ---------- চ্যানেল তালিকা (CHANNEL_1 ... CHANNEL_10) ----------
def load_channels() -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for n in range(1, MAX_CHANNELS + 1):
        raw = os.getenv(f"CHANNEL_{n}", "").strip()
        if not raw:
            continue
        ident = raw.split("|")[0].strip().lstrip("@").lower()
        if ident:
            out.append((n, ident))
    if not out:
        raise RuntimeError("কমপক্ষে CHANNEL_1 সেট করতে হবে")
    return out


CHANNEL_LIST = load_channels()
IDENTS = {ident for _, ident in CHANNEL_LIST}

bot = Bot(BOT_TOKEN)
dp = Dispatcher()


def label(ident: str) -> str:
    return ident if ident.lstrip("-").isdigit() else "@" + ident


# ================== সেটিংস (বট থেকে বদলানো যায়) ==================
# সেটিংস সেভ থাকে আপনার বট-চ্যাটে একটি পিন করা মেসেজে, তাই Render রিস্টার্ট হলেও হারায় না।
PREFIX = "SETTINGS:"
settings: dict[str, dict] = {}
settings_msg_id: int | None = None
pending: dict | None = None  # কোন চ্যানেলের কোন ফিল্ডের জন্য সংখ্যা অপেক্ষা করছে


def default_cfg() -> dict:
    return {"views": DEFAULT_VIEWS_QTY, "reactions": DEFAULT_REACTIONS_QTY, "enabled": True}


async def load_settings() -> None:
    global settings, settings_msg_id
    data = None
    try:
        chat = await bot.get_chat(OWNER_ID)
        pm = chat.pinned_message
        if pm and pm.text and pm.text.startswith(PREFIX):
            data = json.loads(pm.text[len(PREFIX):])
            settings_msg_id = pm.message_id
    except Exception as e:
        log.warning("pinned settings load failed: %s", e)
    if data is None:
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    settings = {k: v for k, v in data.items() if isinstance(v, dict)}
    for ident in IDENTS:
        base = default_cfg()
        base.update(settings.get(ident, {}))
        settings[ident] = base


async def save_settings() -> None:
    global settings_msg_id
    payload = {k: settings[k] for k in settings}
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception as e:
        log.warning("settings file save failed: %s", e)

    text = PREFIX + json.dumps(payload, separators=(",", ":"))
    for _ in range(2):
        try:
            if settings_msg_id:
                await bot.edit_message_text(text, chat_id=OWNER_ID, message_id=settings_msg_id)
            else:
                m = await bot.send_message(OWNER_ID, text, disable_notification=True)
                await bot.pin_chat_message(OWNER_ID, m.message_id, disable_notification=True)
                settings_msg_id = m.message_id
            return
        except Exception as e:
            if "not modified" in str(e).lower():
                return
            log.warning("settings pin save failed: %s", e)
            settings_msg_id = None  # মেসেজ মুছে গেলে নতুন করে পাঠাবে


# ================== ডুপ্লিকেট প্রোটেকশন ==================
def load_store() -> set[str]:
    try:
        with open(STORE_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def save_store(s: set[str]) -> None:
    try:
        with open(STORE_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(s), f)
    except Exception as e:
        log.warning("store save failed: %s", e)


processed: set[str] = load_store()
lock = asyncio.Lock()


# ================== SMM API ==================
async def smm(payload: dict) -> dict:
    data = {"key": SMM_API_KEY, **payload}
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(SMM_API_URL, data=data)
        r.raise_for_status()
        return r.json()


async def place_order(service: int, link: str, qty: int) -> dict:
    return await smm({"action": "add", "service": service, "link": link, "quantity": qty})


async def get_balance() -> str:
    try:
        b = await smm({"action": "balance"})
        return f"{b.get('balance', '?')} {b.get('currency', '')}".strip()
    except Exception as e:
        return f"জানা যায়নি ({e})"


async def notify(text: str) -> None:
    try:
        await bot.send_message(OWNER_ID, text, disable_web_page_preview=True)
    except Exception as e:
        log.error("notify failed: %s", e)


# ================== কন্ট্রোল প্যানেল (শুধু মালিকের জন্য) ==================
def ch_by_num(n: int) -> str | None:
    for num, ident in CHANNEL_LIST:
        if num == n:
            return ident
    return None


async def main_view() -> tuple[str, InlineKeyboardMarkup]:
    bal = await get_balance()
    lines = ["🎛 কন্ট্রোল প্যানেল", f"💰 ব্যালেন্স: {bal}", ""]
    rows = []
    for n, ident in CHANNEL_LIST:
        c = settings[ident]
        st = "🟢" if c["enabled"] else "🔴"
        lines.append(f"{st} {n}. {label(ident)}\n    👁 ভিউ: {c['views']}  |  ❤️ রিঅ্যাকশন: {c['reactions']}")
        rows.append([InlineKeyboardButton(text=f"⚙️ {n}. {label(ident)}", callback_data=f"ch:{n}")])
    rows.append([InlineKeyboardButton(text="📦 সব চ্যানেলে একসাথে সেট", callback_data="all")])
    rows.append([InlineKeyboardButton(text="🔄 রিফ্রেশ / ব্যালেন্স", callback_data="home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def channel_view(n: int) -> tuple[str, InlineKeyboardMarkup]:
    ident = ch_by_num(n)
    c = settings[ident]
    st = "🟢 চালু" if c["enabled"] else "🔴 বন্ধ"
    text = (
        f"⚙️ চ্যানেল {n}: {label(ident)}\n"
        f"অবস্থা: {st}\n"
        f"👁 ভিউ: {c['views']}\n"
        f"❤️ রিঅ্যাকশন: {c['reactions']}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👁 ভিউ বদলান", callback_data=f"set:{n}:views")],
        [InlineKeyboardButton(text="❤️ রিঅ্যাকশন বদলান", callback_data=f"set:{n}:reactions")],
        [InlineKeyboardButton(text="⏯ চালু/বন্ধ করুন", callback_data=f"tg:{n}")],
        [InlineKeyboardButton(text="⬅️ ফিরে যান", callback_data="home")],
    ])
    return text, kb


def all_view() -> tuple[str, InlineKeyboardMarkup]:
    text = "📦 সব চ্যানেলে একসাথে সংখ্যা সেট করুন:"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👁 সবার ভিউ", callback_data="set:all:views")],
        [InlineKeyboardButton(text="❤️ সবার রিঅ্যাকশন", callback_data="set:all:reactions")],
        [InlineKeyboardButton(text="⬅️ ফিরে যান", callback_data="home")],
    ])
    return text, kb


async def safe_edit(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception as e:
        if "not modified" not in str(e).lower():
            log.warning("edit failed: %s", e)


def is_owner(user_id: int | None) -> bool:
    return user_id == OWNER_ID


@dp.message(Command("start", "panel"), F.chat.type == "private")
async def cmd_panel(message: Message):
    global pending
    if not is_owner(message.from_user.id):
        return
    pending = None
    text, kb = await main_view()
    await message.answer(text, reply_markup=kb)


@dp.message(Command("cancel"), F.chat.type == "private")
async def cmd_cancel(message: Message):
    global pending
    if not is_owner(message.from_user.id):
        return
    pending = None
    await message.answer("বাতিল করা হয়েছে। /panel লিখুন।")


@dp.callback_query()
async def on_callback(cb: CallbackQuery):
    global pending
    if not is_owner(cb.from_user.id):
        await cb.answer("অনুমতি নেই", show_alert=True)
        return
    data = cb.data or ""
    await cb.answer()

    if data == "home":
        pending = None
        text, kb = await main_view()
        await safe_edit(cb, text, kb)

    elif data == "all":
        pending = None
        text, kb = all_view()
        await safe_edit(cb, text, kb)

    elif data.startswith("ch:"):
        pending = None
        n = int(data.split(":")[1])
        if ch_by_num(n):
            text, kb = channel_view(n)
            await safe_edit(cb, text, kb)

    elif data.startswith("tg:"):
        n = int(data.split(":")[1])
        ident = ch_by_num(n)
        if ident:
            settings[ident]["enabled"] = not settings[ident]["enabled"]
            await save_settings()
            text, kb = channel_view(n)
            await safe_edit(cb, text, kb)

    elif data.startswith("set:"):
        _, target, field = data.split(":")
        pending = {"target": target, "field": field}
        name = "ভিউ" if field == "views" else "রিঅ্যাকশন"
        where = "সব চ্যানেলের" if target == "all" else f"চ্যানেল {target}-এর"
        await cb.message.answer(
            f"✏️ {where} {name} কত করে যাবে? শুধু সংখ্যা লিখে পাঠান (যেমন 1000)।\nবাতিল করতে /cancel"
        )


@dp.message(F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def on_text(message: Message):
    global pending
    if not is_owner(message.from_user.id):
        return
    if not pending:
        await message.answer("প্যানেল খুলতে /panel লিখুন।")
        return
    raw = message.text.strip().replace(",", "")
    if not raw.isdigit() or not (1 <= int(raw) <= MAX_QTY):
        await message.answer("❌ সঠিক সংখ্যা লিখুন (যেমন 1000)।")
        return
    qty = int(raw)
    field, target = pending["field"], pending["target"]
    pending = None

    if target == "all":
        for ident in IDENTS:
            settings[ident][field] = qty
    else:
        ident = ch_by_num(int(target))
        if not ident:
            return
        settings[ident][field] = qty
    await save_settings()

    await message.answer("✅ সেভ হয়েছে।")
    text, kb = await main_view()
    await message.answer(text, reply_markup=kb)


# ================== চ্যানেল পোস্ট হ্যান্ডলার ==================
def find_ident(message: Message) -> str | None:
    username = (message.chat.username or "").lower()
    for ident in (str(message.chat.id), username):
        if ident and ident in IDENTS:
            return ident
    return None


@dp.channel_post()
async def on_channel_post(message: Message):
    ident = find_ident(message)
    if ident is None:
        await notify(
            f"🚨 অনুমোদিত নয় এমন চ্যানেল ({message.chat.title} | id: {message.chat.id}) থেকে "
            f"পোস্ট এসেছে। অর্ডার দেওয়া হয়নি। কেউ বটকে অ্যাডমিন বানিয়েছে কি না দেখুন।"
        )
        return

    cfg = settings[ident]
    if not cfg["enabled"]:
        return

    username = message.chat.username
    if not username:
        await notify(f"⚠️ {message.chat.title} পাবলিক নয় (username নেই), অর্ডার দেওয়া যায়নি।")
        return

    key = f"{message.chat.id}:{message.message_id}"
    async with lock:
        if key in processed:
            return
        processed.add(key)
        save_store(processed)

    link = f"https://t.me/{username}/{message.message_id}"
    lines = [f"📌 নতুন পোস্ট: {link}"]

    for name, service, qty in (
        ("Views", VIEWS_SERVICE_ID, cfg["views"]),
        ("Reactions", REACTIONS_SERVICE_ID, cfg["reactions"]),
    ):
        try:
            res = await place_order(service, link, qty)
            if "order" in res:
                lines.append(f"✅ {name}: {qty} | Order ID: {res['order']}")
            else:
                lines.append(f"❌ {name} এরর: {res.get('error', res)}")
        except Exception as e:
            lines.append(f"❌ {name} ব্যর্থ: {e}")

    lines.append(f"💰 ব্যালেন্স: {await get_balance()}")
    await notify("\n".join(lines))


# ================== হেলথ সার্ভার (Render-এর জন্য) ==================
async def start_health_server():
    app = web.Application()

    async def ok(_):
        return web.Response(text="bot is running")

    app.router.add_get("/", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def main():
    await start_health_server()
    await load_settings()
    await save_settings()
    await notify("🤖 বট চালু হয়েছে। কন্ট্রোল প্যানেল খুলতে /panel লিখুন।")
    await dp.start_polling(bot, allowed_updates=["channel_post", "message", "callback_query"])


if __name__ == "__main__":
    asyncio.run(main())
