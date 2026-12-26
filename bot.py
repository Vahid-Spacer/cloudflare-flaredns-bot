import asyncio
import hashlib
import html
import ipaddress
import json
import logging
import os
import re
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, ErrorEvent, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from config import BOT_TOKEN, ADMIN_ID, API_URL, ACCOUNTS_FILE, ICONS


dp = Dispatcher()
user_cache: dict[int, dict] = {}

ACCOUNTS_PATH = Path(__file__).resolve().parent / ACCOUNTS_FILE
RECORD_TYPES = ["A", "AAAA", "CNAME", "TXT", "MX", "NS"]
PROXIABLE = {"A", "AAAA", "CNAME"}
ZONES_PER_PAGE = 6
RECORDS_PER_PAGE = 8


# ==================== کمکی ====================
def esc(value) -> str:
    return html.escape(str(value), quote=False)


def icon(key: str, default: str = "🔹") -> str:
    return ICONS.get(key, default)


def short(value: str, size: int) -> str:
    return value if len(value) <= size else value[:size] + "…"


def cache_of(uid: int) -> dict:
    return user_cache.setdefault(uid, {})


def keyboard(*rows):
    """هر ردیف: لیستی از (متن، callback_data)"""
    kb = InlineKeyboardBuilder()
    for row in rows:
        if row:
            line = InlineKeyboardBuilder()
            for text, data in row:
                line.button(text=text, callback_data=data)
            line.adjust(len(row))
            kb.attach(line)
    return kb.as_markup()


def back_btn(target: str = "home"):
    return keyboard([(f"{icon('BACK')} بازگشت", target)])


async def show(event, text: str, markup=None):
    """برای دکمه پیام را ویرایش می‌کند و برای پیام متنی پاسخ می‌دهد."""
    if isinstance(event, Message):
        return await event.answer(text, reply_markup=markup, disable_web_page_preview=True)
    try:
        return await event.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            raise


# ==================== دسترسی ====================
@dp.update.outer_middleware()
async def admin_only(handler, event, data):
    user = data.get("event_from_user")
    chat = data.get("event_chat")
    if not user or user.id != ADMIN_ID or (chat and chat.type != "private"):
        return None
    return await handler(event, data)


@dp.callback_query.outer_middleware()
async def always_answer(handler, event: CallbackQuery, data):
    try:
        return await handler(event, data)
    finally:
        try:
            await event.answer()
        except TelegramAPIError:
            pass  # قبلاً پاسخ داده شده


# ==================== فایل اکانت‌ها ====================
def load_accounts() -> dict:
    if not ACCOUNTS_PATH.exists():
        return {}
    try:
        data = json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # فایل خراب را نگه می‌داریم تا با ذخیره بعدی از بین نرود
        backup = ACCOUNTS_PATH.with_name(ACCOUNTS_PATH.name + ".broken")
        os.replace(ACCOUNTS_PATH, backup)
        logging.error("accounts file is corrupted, moved to %s", backup)
        return {}
    if isinstance(data, list):
        return {i["name"]: i["token"] for i in data if isinstance(i, dict) and "name" in i and "token" in i}
    return data if isinstance(data, dict) else {}


def write_accounts(data: dict):
    tmp = ACCOUNTS_PATH.with_name(ACCOUNTS_PATH.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, ACCOUNTS_PATH)


def acc_key(name: str) -> str:
    return hashlib.sha1(name.encode()).hexdigest()[:16]


def find_account(key: str) -> str | None:
    return next((n for n in load_accounts() if acc_key(n) == key), None)


def active_account(uid: int) -> str | None:
    cache = cache_of(uid)
    accounts = load_accounts()
    name = cache.get("active_acc")
    if name in accounts:
        return name
    name = next(iter(accounts)) if len(accounts) == 1 else None
    cache["active_acc"] = name
    return name


def set_active(uid: int, name: str | None):
    # داده‌های دامنه متعلق به اکانت قبلی نباید باقی بماند
    user_cache[uid] = {"active_acc": name}


# ==================== Cloudflare API ====================
class CFError(Exception):
    pass


async def cf_call(token: str, method: str, endpoint: str, data: dict | None = None, raw: bool = False):
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with ClientSession(timeout=ClientTimeout(total=25)) as s:
            async with s.request(method, API_URL + endpoint, headers=headers, json=data) as r:
                if raw and r.status == 200:
                    return await r.text()
                j = await r.json(content_type=None)
    except asyncio.TimeoutError:
        raise CFError("کلودفلر در زمان مقرر پاسخ نداد.")
    except (ClientError, ValueError):
        raise CFError("ارتباط با کلودفلر برقرار نشد یا پاسخ نامعتبر بود.")
    if not isinstance(j, dict) or not j.get("success"):
        errors = j.get("errors", []) if isinstance(j, dict) else []
        raise CFError("\n".join(e.get("message", "") for e in errors) or "Cloudflare error")
    return j if method == "GET" else j.get("result")


async def cf_list(token: str, endpoint: str) -> list:
    """همه صفحه‌ها را می‌خواند."""
    items, page = [], 1
    sep = "&" if "?" in endpoint else "?"
    while True:
        j = await cf_call(token, "GET", f"{endpoint}{sep}page={page}&per_page=50")
        items += j["result"]
        if page >= (j.get("result_info") or {}).get("total_pages", 1):
            return items
        page += 1


def token_of(uid: int) -> str:
    name = active_account(uid)
    if not name:
        raise CFError("هنوز اکانتی انتخاب نکرده‌اید. از «مدیریت اکانت‌ها» یکی را انتخاب کنید.")
    return load_accounts()[name]


def zone_of(uid: int) -> tuple[str, str]:
    cache = cache_of(uid)
    if "zone_id" not in cache:
        raise CFError("اطلاعات دامنه منقضی شده است. دامنه را دوباره از لیست انتخاب کنید.")
    return cache["zone_id"], cache["zone_name"]


async def get_record(uid: int, rid: str) -> dict:
    zid, _ = zone_of(uid)
    return (await cf_call(token_of(uid), "GET", f"/zones/{zid}/dns_records/{rid}"))["result"]


# ==================== اعتبارسنجی ====================
HOST_RE = re.compile(r"^[\w-]+(\.[\w-]+)+\.?$")


def check_content(rtype: str, value: str) -> str | None:
    """در صورت مشکل، متن خطا را برمی‌گرداند."""
    if not value:
        return "مقدار خالی است."
    if rtype in ("A", "AAAA"):
        version = 4 if rtype == "A" else 6
        try:
            ok = ipaddress.ip_address(value).version == version
        except ValueError:
            ok = False
        return None if ok else f"برای رکورد {rtype} یک آدرس IPv{version} معتبر بفرستید."
    if rtype in ("CNAME", "MX", "NS"):
        try:
            ipaddress.ip_address(value)
            return f"رکورد {rtype} به نام دامنه نیاز دارد، نه IP."
        except ValueError:
            pass
        if value != "@" and not HOST_RE.match(value):
            return "نام دامنه معتبر نیست. مثال: host.example.com"
    return None


def parse_ttl(value: str) -> int | None:
    if not value.isdigit():
        return None
    ttl = int(value)
    return ttl if ttl == 1 or 30 <= ttl <= 86400 else None


def parse_priority(value: str) -> int | None:
    return int(value) if value.isdigit() and int(value) <= 65535 else None


CONTENT_HINT = {
    "A": "192.0.2.1", "AAAA": "2001:db8::1", "CNAME": "target.example.com",
    "TXT": "v=spf1 -all", "MX": "mail.example.com", "NS": "ns1.example.com",
}
TTL_PROMPT = "عدد 1 (اتوماتیک) یا بین 30 تا 86400 ثانیه:"


# ==================== FSM ====================
class AccountForm(StatesGroup):
    name = State()
    token = State()


class RecordForm(StatesGroup):
    type = State()
    name = State()
    content = State()
    priority = State()
    ttl = State()
    proxied = State()


class EditForm(StatesGroup):
    value = State()
    retype_content = State()
    retype_priority = State()


class SearchForm(StatesGroup):
    query = State()


# ==================== منوها ====================
def header(title: str, uid: int) -> str:
    name = cache_of(uid).get("active_acc") or "انتخاب نشده"
    return (
        f"<b>☁️ Cloudflare Manager | {esc(title)}</b>\n"
        f"👤 اکانت فعال: <code>{esc(name)}</code>\n"
        "━━━━━━━━━━━━━━━━\n"
    )


def main_menu():
    return keyboard(
        [(f"{icon('ZONES')} دامنه‌های من", "zones"), (f"{icon('ACCOUNTS')} مدیریت اکانت‌ها", "accounts")],
        [(f"{icon('STATS')} آمار پیشرفته", "stats"), (f"{icon('HELP')} راهنما", "help")],
        [(f"{icon('LOGOUT')} خروج / تغییر اکانت", "logout")],
    )


async def send_home(event, uid: int):
    active_account(uid)
    if load_accounts():
        return await show(event, header("منوی اصلی", uid) + "یک گزینه را انتخاب کنید:", main_menu())
    await show(
        event,
        "👋 <b>سلام مدیر!</b>\n\nهنوز هیچ اکانت کلودفلری اضافه نشده است.\nبرای شروع، یک توکن اضافه کنید.",
        keyboard([(f"{icon('ADD')} افزودن اولین اکانت", "acc_add")], [("🎓 آموزش دریافت توکن", "tutorial")]),
    )


@dp.message(Command("start", "cancel"))
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    await send_home(m, m.from_user.id)


@dp.callback_query(F.data == "home")
async def go_home(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await send_home(cb, cb.from_user.id)


@dp.callback_query(F.data == "noop")
async def noop(cb: CallbackQuery):
    pass


@dp.callback_query(F.data == "logout")
async def logout(cb: CallbackQuery, state: FSMContext):
    set_active(cb.from_user.id, None)
    await state.clear()
    await cb.answer("از اکانت فعلی خارج شدید.")
    await render_accounts(cb, auto_select=False)


@dp.callback_query(F.data == "help")
async def help_menu(cb: CallbackQuery):
    await show(cb, header("راهنما", cb.from_user.id) + (
        "• <b>دامنه‌های من:</b> رکوردها را ببینید، جستجو و فیلتر کنید، بسازید، ویرایش و حذف کنید.\n"
        "• <b>تغییر نوع:</b> از صفحه رکورد، نوع آن را عوض کنید (مثلاً A به CNAME).\n"
        "• <b>خروجی BIND:</b> از همه رکوردهای دامنه فایل پشتیبان بگیرید.\n"
        "• <b>/cancel:</b> لغو عملیات جاری."
    ), back_btn())


@dp.callback_query(F.data == "tutorial")
async def tutorial(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, (
        "<b>🎓 آموزش دریافت API Token</b>\n━━━━━━━━━━━━━━━━\n\n"
        "1️⃣ وارد <a href='https://dash.cloudflare.com'>dash.cloudflare.com</a> شوید.\n"
        "2️⃣ My Profile → API Tokens → Create Token\n"
        "3️⃣ قالب Edit zone DNS را انتخاب کنید.\n"
        "4️⃣ در Zone Resources دامنه‌های موردنظر را انتخاب کنید.\n"
        "5️⃣ Continue to summary → Create Token\n"
        "6️⃣ توکن را کپی و در ربات وارد کنید."
    ), keyboard([(f"{icon('ADD')} افزودن اکانت", "acc_add")], [(f"{icon('BACK')} منوی اصلی", "home")]))


# ==================== اکانت‌ها ====================
async def render_accounts(cb: CallbackQuery, auto_select: bool = True):
    uid = cb.from_user.id
    active = active_account(uid) if auto_select else cache_of(uid).get("active_acc")
    accounts = load_accounts()
    rows = [
        [(f"{'🔵' if n == active else '⚪️'} {n}", f"accsel:{acc_key(n)}"),
         (f"{icon('DELETE')} حذف", f"accdel:{acc_key(n)}")]
        for n in accounts
    ]
    rows.append([(f"{icon('ADD')} افزودن اکانت جدید", "acc_add")])
    rows.append([(f"{icon('BACK')} بازگشت به خانه", "home")])
    msg = "روی نام برای ورود و روی حذف برای پاک‌کردن بزنید:" if accounts else "لیست اکانت‌ها خالی است."
    await show(cb, header("مدیریت حساب‌ها", uid) + msg, keyboard(*rows))


@dp.callback_query(F.data == "accounts")
async def accounts_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await render_accounts(cb)


@dp.callback_query(F.data.startswith("accsel:"))
async def acc_select(cb: CallbackQuery, state: FSMContext):
    name = find_account(cb.data.split(":", 1)[1])
    if not name:
        return await cb.answer("اکانت پیدا نشد.", show_alert=True)
    await state.clear()
    set_active(cb.from_user.id, name)
    await cb.answer(f"اکانت «{short(name, 50)}» فعال شد")
    await render_accounts(cb)


@dp.callback_query(F.data.startswith("accdel:"))
async def acc_delete_ask(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1]
    name = find_account(key)
    if not name:
        return await cb.answer("اکانت پیدا نشد.", show_alert=True)
    await show(cb, f"⚠️ از حذف اکانت «<b>{esc(name)}</b>» مطمئن هستید؟", keyboard(
        [(f"{icon('CONFIRM')} بله، حذف کن", f"accdelok:{key}"), (f"{icon('CANCEL')} انصراف", "accounts")]
    ))


@dp.callback_query(F.data.startswith("accdelok:"))
async def acc_delete(cb: CallbackQuery):
    uid = cb.from_user.id
    name = find_account(cb.data.split(":", 1)[1])
    if not name:
        return await cb.answer("اکانت پیدا نشد.", show_alert=True)
    accounts = load_accounts()
    del accounts[name]
    write_accounts(accounts)
    if cache_of(uid).get("active_acc") == name:
        set_active(uid, None)
    await render_accounts(cb)


@dp.callback_query(F.data == "acc_add")
async def acc_add(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(AccountForm.name)
    await show(cb, "✍️ <b>نام اکانت را وارد کنید:</b>\nمثال: شخصی، شرکت", back_btn("accounts"))


@dp.message(AccountForm.name, F.text)
async def acc_add_name(m: Message, state: FSMContext):
    name = m.text.strip()
    if not name or name.startswith("/") or len(name) > 40:
        return await m.answer("نام باید بین 1 تا 40 کاراکتر باشد و با / شروع نشود.")
    if name in load_accounts():
        return await m.answer("اکانتی با این نام وجود دارد. نام دیگری بفرستید.")
    await state.update_data(name=name)
    await state.set_state(AccountForm.token)
    await m.answer(f"{icon('KEY')} <b>حالا API Token را ارسال کنید:</b>",
                   reply_markup=keyboard([(f"{icon('CANCEL')} انصراف", "accounts")]))


@dp.message(AccountForm.token, F.text)
async def acc_add_token(m: Message, state: FSMContext):
    name = (await state.get_data())["name"]
    token = m.text.strip()
    try:
        await m.delete()  # توکن در تاریخچه چت نماند
    except TelegramAPIError:
        pass
    try:
        # با لیست دامنه‌ها بررسی می‌کنیم تا توکن‌های ساخته‌شده در سطح Account هم پذیرفته شوند
        await cf_call(token, "GET", "/zones?per_page=5")
    except CFError as e:
        return await m.answer(f"{icon('ERROR')} <b>توکن پذیرفته نشد:</b>\n{esc(e)}\nدوباره ارسال کنید یا /cancel بزنید.")
    accounts = load_accounts()
    accounts[name] = token
    write_accounts(accounts)
    set_active(m.from_user.id, name)
    await state.clear()
    await m.answer(f"{icon('SUCCESS')} اکانت <b>{esc(name)}</b> اضافه و فعال شد.", reply_markup=main_menu())


# ==================== آمار ====================
@dp.callback_query(F.data == "stats")
async def stats(cb: CallbackQuery):
    accounts = load_accounts()
    if not accounts:
        return await cb.answer("هیچ اکانتی وجود ندارد.", show_alert=True)
    await show(cb, f"{icon('SPINNER')} در حال دریافت اطلاعات...")
    total = active = 0
    lines = []
    for name, token in accounts.items():
        try:
            zones = await cf_list(token, "/zones")
        except CFError as e:
            lines.append(f"🔹 <b>{esc(name)}:</b> {icon('ERROR')} {esc(short(str(e), 80))}")
            continue
        ok = sum(z["status"] == "active" for z in zones)
        total += len(zones)
        active += ok
        lines.append(f"🔹 <b>{esc(name)}:</b> {len(zones)} دامنه ({ok} فعال، {len(zones) - ok} غیرفعال)")
    text = header("گزارش جامع", cb.from_user.id) + (
        f"👥 اکانت‌ها: {len(accounts)}\n🌍 دامنه‌ها: {total}\n"
        f"{icon('ACTIVE')} فعال: {active}\n{icon('WARNING')} غیرفعال: {total - active}\n━━━━━━━━━━━━━━━━\n"
    )
    for line in lines:
        if len(text) + len(line) > 3900:
            text += "…"
            break
        text += line + "\n"
    await show(cb, text, back_btn())


# ==================== دامنه‌ها ====================
def pager(page: int, total_pages: int, prefix: str) -> list:
    row = []
    if page > 0:
        row.append(("◀️ قبلی", f"{prefix}:{page - 1}"))
    row.append((f"{page + 1}/{total_pages}", "noop"))
    if page + 1 < total_pages:
        row.append(("بعدی ▶️", f"{prefix}:{page + 1}"))
    return row


async def render_zones(cb: CallbackQuery, page: int):
    uid = cb.from_user.id
    zones = cache_of(uid).get("zones", [])
    if not zones:
        return await show(cb, header("دامنه‌ها", uid) + "❌ دامنه‌ای یافت نشد.", back_btn())
    pages = (len(zones) - 1) // ZONES_PER_PAGE + 1
    page = min(max(page, 0), pages - 1)
    part = zones[page * ZONES_PER_PAGE:(page + 1) * ZONES_PER_PAGE]
    rows = [[(f"{'🟢' if z['status'] == 'active' else '🟠'} {z['name']}", f"zone:{z['id']}")] for z in part]
    rows.append(pager(page, pages, "zpage"))
    rows.append([(f"{icon('BACK')} منوی اصلی", "home")])
    await show(cb, header("انتخاب دامنه", uid) + "دامنه مورد نظر را انتخاب کنید:", keyboard(*rows))


@dp.callback_query(F.data == "zones")
async def zones_list(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = cb.from_user.id
    token = token_of(uid)
    cache_of(uid)["zones"] = await cf_list(token, "/zones")
    await render_zones(cb, 0)


@dp.callback_query(F.data.startswith("zpage:"))
async def zone_page(cb: CallbackQuery):
    await render_zones(cb, int(cb.data.split(":")[1]))


# ==================== رکوردها ====================
def short_name(name: str, zone: str) -> str:
    if name == zone:
        return "@"
    return name.removesuffix(f".{zone}")


def visible_records(cache: dict) -> list:
    records = cache.get("records", [])
    if cache.get("filter"):
        records = [r for r in records if r["type"] == cache["filter"]]
    q = cache.get("query", "").lower()
    if q:
        records = [r for r in records if q in r["name"].lower() or q in r.get("content", "").lower()]
    return records


async def render_records(event, uid: int, page: int = 0):
    cache = cache_of(uid)
    _, zone = zone_of(uid)
    records = visible_records(cache)
    pages = max(len(records) - 1, 0) // RECORDS_PER_PAGE + 1
    page = min(max(page, 0), pages - 1)
    cache["page"] = page

    rows = [[(f"{icon('ADD')} رکورد جدید", "new"), ("🔍 جستجو", "search"),
             (f"🧩 {cache.get('filter') or 'همه'}", "filter")]]
    for r in records[page * RECORDS_PER_PAGE:(page + 1) * RECORDS_PER_PAGE]:
        proxy = icon("PROXIED") if r.get("proxied") else icon("DNS_ONLY")
        label = f"{r['type']} {short(short_name(r['name'], zone), 25)} ➜ {short(r.get('content', ''), 18)} {proxy}"
        rows.append([(label, f"rec:{r['id']}")])
    rows.append(pager(page, pages, "rpage"))
    if cache.get("query"):
        rows.append([("✖️ حذف جستجو", "search_clear")])
    rows.append([(f"{icon('REFRESH')} رفرش", "reload"), ("📤 خروجی BIND", "export")])
    rows.append([(f"{icon('BACK')} لیست دامنه‌ها", "zones")])

    text = header(f"مدیریت {zone}", uid) + f"رکوردها: {len(records)} از {len(cache.get('records', []))}"
    if cache.get("query"):
        text += f"\n🔍 جستجو: <code>{esc(cache['query'])}</code>"
    await show(event, text, keyboard(*rows))


async def load_records(uid: int):
    zid, _ = zone_of(uid)
    cache_of(uid)["records"] = await cf_list(token_of(uid), f"/zones/{zid}/dns_records")


@dp.callback_query(F.data.startswith("zone:"))
async def open_zone(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = cb.from_user.id
    zid = cb.data.split(":")[1]
    cache = cache_of(uid)
    zone = next((z for z in cache.get("zones", []) if z["id"] == zid), None)
    if not zone:
        zone = (await cf_call(token_of(uid), "GET", f"/zones/{zid}"))["result"]
    cache.update(zone_id=zid, zone_name=zone["name"], filter=None, query="")
    await load_records(uid)
    await render_records(cb, uid)


@dp.callback_query(F.data.in_({"reload", "records"}))
async def reload_records(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = cb.from_user.id
    await load_records(uid)
    await render_records(cb, uid, cache_of(uid).get("page", 0))


@dp.callback_query(F.data.startswith("rpage:"))
async def record_page(cb: CallbackQuery):
    await render_records(cb, cb.from_user.id, int(cb.data.split(":")[1]))


@dp.callback_query(F.data == "filter")
async def filter_menu(cb: CallbackQuery):
    zone_of(cb.from_user.id)
    types = [(t, f"setfilter:{t}") for t in RECORD_TYPES]
    await show(cb, "نمایش کدام نوع رکورد؟", keyboard(types[:3], types[3:], [("همه", "setfilter:")]))


@dp.callback_query(F.data.startswith("setfilter:"))
async def set_filter(cb: CallbackQuery):
    cache_of(cb.from_user.id)["filter"] = cb.data.split(":")[1] or None
    await render_records(cb, cb.from_user.id)


@dp.callback_query(F.data == "search")
async def search_start(cb: CallbackQuery, state: FSMContext):
    zone_of(cb.from_user.id)
    await state.set_state(SearchForm.query)
    await show(cb, "🔍 بخشی از نام یا مقدار رکورد را بفرستید:", back_btn("records"))


@dp.message(SearchForm.query, F.text)
async def search_apply(m: Message, state: FSMContext):
    await state.clear()
    cache_of(m.from_user.id)["query"] = m.text.strip()
    await render_records(m, m.from_user.id)


@dp.callback_query(F.data == "search_clear")
async def search_clear(cb: CallbackQuery):
    cache_of(cb.from_user.id)["query"] = ""
    await render_records(cb, cb.from_user.id)


@dp.callback_query(F.data == "export")
async def export_zone(cb: CallbackQuery):
    uid = cb.from_user.id
    zid, zone = zone_of(uid)
    text = await cf_call(token_of(uid), "GET", f"/zones/{zid}/dns_records/export", raw=True)
    await cb.message.answer_document(BufferedInputFile(text.encode(), filename=f"{zone}.txt"),
                                     caption=f"پشتیبان رکوردهای {esc(zone)}")


# ==================== ساخت رکورد ====================
@dp.callback_query(F.data == "new")
async def new_record(cb: CallbackQuery, state: FSMContext):
    zid, zone = zone_of(cb.from_user.id)
    await state.clear()
    await state.set_state(RecordForm.type)
    await state.update_data(zid=zid)
    types = [(t, f"newtype:{t}") for t in RECORD_TYPES]
    await show(cb, f"➕ رکورد جدید در <b>{esc(zone)}</b>\n1️⃣ نوع رکورد را انتخاب کنید:",
               keyboard(types[:3], types[3:], [(f"{icon('CANCEL')} لغو", "records")]))


CANCEL_NEW = keyboard([("❌ لغو", "records")])


@dp.callback_query(RecordForm.type, F.data.startswith("newtype:"))
async def new_type(cb: CallbackQuery, state: FSMContext):
    rtype = cb.data.split(":")[1]
    await state.update_data(type=rtype)
    await state.set_state(RecordForm.name)
    await show(cb, f"نوع: <b>{rtype}</b>\n2️⃣ نام رکورد را بفرستید (برای ریشه دامنه <code>@</code>):", CANCEL_NEW)


@dp.message(RecordForm.name, F.text)
async def new_name(m: Message, state: FSMContext):
    name = m.text.strip()
    if not name or " " in name or name.startswith("/"):
        return await m.answer("نام نامعتبر است، دوباره بفرستید.", reply_markup=CANCEL_NEW)
    await state.update_data(name=name)
    await state.set_state(RecordForm.content)
    rtype = (await state.get_data())["type"]
    await m.answer(f"3️⃣ مقدار را بفرستید:\nمثال: <code>{CONTENT_HINT[rtype]}</code>", reply_markup=CANCEL_NEW)


@dp.message(RecordForm.content, F.text)
async def new_content(m: Message, state: FSMContext):
    value = m.text.strip()
    rtype = (await state.get_data())["type"]
    if error := check_content(rtype, value):
        return await m.answer(error, reply_markup=CANCEL_NEW)
    await state.update_data(content=value)
    if rtype == "MX":
        await state.set_state(RecordForm.priority)
        return await m.answer("اولویت (Priority) را بفرستید، مثلاً <code>10</code>:", reply_markup=CANCEL_NEW)
    await state.set_state(RecordForm.ttl)
    await m.answer(f"4️⃣ TTL را بفرستید. {TTL_PROMPT}", reply_markup=CANCEL_NEW)


@dp.message(RecordForm.priority, F.text)
async def new_priority(m: Message, state: FSMContext):
    priority = parse_priority(m.text.strip())
    if priority is None:
        return await m.answer("عددی بین 0 تا 65535 بفرستید.", reply_markup=CANCEL_NEW)
    await state.update_data(priority=priority)
    await state.set_state(RecordForm.ttl)
    await m.answer(f"4️⃣ TTL را بفرستید. {TTL_PROMPT}", reply_markup=CANCEL_NEW)


@dp.message(RecordForm.ttl, F.text)
async def new_ttl(m: Message, state: FSMContext):
    ttl = parse_ttl(m.text.strip())
    if ttl is None:
        return await m.answer(f"TTL نامعتبر است. {TTL_PROMPT}", reply_markup=CANCEL_NEW)
    await state.update_data(ttl=ttl)
    if (await state.get_data())["type"] not in PROXIABLE:
        return await create_record(m, state, m.from_user.id, False)
    await state.set_state(RecordForm.proxied)
    await m.answer("5️⃣ وضعیت پروکسی:", reply_markup=keyboard(
        [(f"{icon('PROXIED')} Proxied", "newproxy:1"), (f"{icon('DNS_ONLY')} DNS Only", "newproxy:0")],
        [("❌ لغو", "records")],
    ))


@dp.callback_query(RecordForm.proxied, F.data.startswith("newproxy:"))
async def new_proxy(cb: CallbackQuery, state: FSMContext):
    await create_record(cb, state, cb.from_user.id, cb.data.endswith("1"))


async def create_record(event, state: FSMContext, uid: int, proxied: bool):
    data = await state.get_data()
    await state.clear()
    payload = {k: data[k] for k in ("type", "name", "content", "ttl", "priority") if k in data}
    payload["proxied"] = proxied
    await cf_call(token_of(uid), "POST", f"/zones/{data['zid']}/dns_records", payload)
    await show(event, f"{icon('SUCCESS')} <b>رکورد ساخته شد.</b>",
               keyboard([(f"{icon('BACK')} بازگشت به لیست", "records")]))


# ==================== جزئیات و ویرایش ====================
def record_view(r: dict):
    rid = r["id"]
    text = (
        "<b>📋 جزئیات رکورد</b>\n━━━━━━━━━━━━━━━━\n"
        f"{icon('TYPE')} نوع: <b>{r['type']}</b>\n"
        f"{icon('NAME')} نام: <code>{esc(r['name'])}</code>\n"
        f"{icon('TARGET')} مقدار: <code>{esc(short(r.get('content', ''), 3000))}</code>\n"
        f"{icon('TTL')} TTL: {'Auto' if r['ttl'] == 1 else r['ttl']}\n"
    )
    if r["type"] == "MX":
        text += f"🔢 اولویت: {r.get('priority')}\n"
    if r["type"] in PROXIABLE:
        text += f"🛡 پروکسی: {'✅ Proxied' if r.get('proxied') else 'DNS Only'}\n"
    if r.get("comment"):
        text += f"📝 کامنت: {esc(r['comment'])}\n"

    rows = []
    if r["type"] in RECORD_TYPES:
        rows.append([("🔀 تغییر نوع", f"types:{rid}"), ("✏️ تغییر نام", f"edit:name:{rid}")])
        rows.append([("✏️ تغییر مقدار", f"edit:content:{rid}"), ("✏️ تغییر TTL", f"edit:ttl:{rid}")])
    extra = [("📝 کامنت", f"edit:comment:{rid}")]
    if r["type"] == "MX":
        extra.append(("🔢 اولویت", f"edit:priority:{rid}"))
    if r["type"] in PROXIABLE:
        extra.append(("🔌 خاموش‌کردن پروکسی" if r.get("proxied") else "☁️ روشن‌کردن پروکسی",
                      f"proxy:{0 if r.get('proxied') else 1}:{rid}"))
    rows.append(extra)
    rows.append([(f"{icon('DELETE')} حذف رکورد", f"del:{rid}")])
    rows.append([(f"{icon('BACK')} بازگشت", "records")])
    return text, keyboard(*rows)


@dp.callback_query(F.data.startswith("rec:"))
async def record_details(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, *record_view(await get_record(cb.from_user.id, cb.data.split(":")[1])))


async def save_record(event, uid: int, zid: str, rid: str, method: str, payload: dict):
    updated = await cf_call(token_of(uid), method, f"/zones/{zid}/dns_records/{rid}", payload)
    text, markup = record_view(updated)
    await show(event, f"{icon('SUCCESS')} تغییر اعمال شد.\n\n{text}", markup)


@dp.callback_query(F.data.startswith("proxy:"))
async def toggle_proxy(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    _, value, rid = cb.data.split(":")
    zid, _ = zone_of(cb.from_user.id)
    await save_record(cb, cb.from_user.id, zid, rid, "PATCH", {"proxied": value == "1"})


@dp.callback_query(F.data.startswith("edit:"))
async def edit_start(cb: CallbackQuery, state: FSMContext):
    _, field, rid = cb.data.split(":")
    r = await get_record(cb.from_user.id, rid)
    zid, _ = zone_of(cb.from_user.id)
    await state.clear()
    await state.set_state(EditForm.value)
    await state.update_data(field=field, rid=rid, zid=zid, rtype=r["type"])
    label = {"name": "نام", "content": "مقدار", "ttl": "TTL", "comment": "کامنت", "priority": "اولویت"}[field]
    hint = f"\n{TTL_PROMPT}" if field == "ttl" else "\nبرای حذف کامنت <code>-</code> بفرستید." if field == "comment" else ""
    await show(cb, f"{label} فعلی: <code>{esc(short(str(r.get(field) or '—'), 3000))}</code>\n"
                   f"{label} جدید را بفرستید:{hint}", back_btn(f"rec:{rid}"))


@dp.message(EditForm.value, F.text)
async def edit_apply(m: Message, state: FSMContext):
    data = await state.get_data()
    field, rid, value = data["field"], data["rid"], m.text.strip()
    error = None
    if field == "content":
        error = check_content(data["rtype"], value)
    elif field == "ttl":
        value = parse_ttl(value)
        error = None if value is not None else f"TTL نامعتبر است. {TTL_PROMPT}"
    elif field == "priority":
        value = parse_priority(value)
        error = None if value is not None else "عددی بین 0 تا 65535 بفرستید."
    elif field == "name":
        error = "نام نامعتبر است." if not value or " " in value or value.startswith("/") else None
    elif field == "comment" and value == "-":
        value = ""
    if error:
        return await m.answer(error, reply_markup=back_btn(f"rec:{rid}"))
    await state.clear()
    # PATCH فقط همین فیلد را تغییر می‌دهد و بقیه تنظیمات رکورد حفظ می‌شود
    await save_record(m, m.from_user.id, data["zid"], rid, "PATCH", {field: value})


# ---------- تغییر نوع رکورد ----------
@dp.callback_query(F.data.startswith("types:"))
async def type_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rid = cb.data.split(":")[1]
    r = await get_record(cb.from_user.id, rid)
    types = [(f"✔️ {t}" if t == r["type"] else t, "noop" if t == r["type"] else f"retype:{t}:{rid}")
             for t in RECORD_TYPES]
    await show(cb, f"🔀 نوع فعلی: <b>{r['type']}</b>\nنوع جدید را انتخاب کنید:",
               keyboard(types[:3], types[3:], [(f"{icon('BACK')} بازگشت", f"rec:{rid}")]))


@dp.callback_query(F.data.startswith("retype:"))
async def retype_start(cb: CallbackQuery, state: FSMContext):
    _, new_type, rid = cb.data.split(":")
    r = await get_record(cb.from_user.id, rid)
    zid, _ = zone_of(cb.from_user.id)
    await state.set_state(EditForm.retype_content)
    await state.set_data({"zid": zid, "rid": rid, "new_type": new_type, "old": r})

    rows = []
    content = r.get("content", "")
    if not check_content(new_type, content):
        rows.append([("✅ همین مقدار فعلی", "keep")])
    rows.append([(f"{icon('CANCEL')} انصراف", f"rec:{rid}")])
    await show(cb, f"🔀 <b>{r['type']} ➜ {new_type}</b>\n"
                   f"مقدار فعلی: <code>{esc(short(content, 3000))}</code>\n\n"
                   f"مقدار جدید را بفرستید، مثلاً <code>{CONTENT_HINT[new_type]}</code>", keyboard(*rows))


async def retype_content(event, state: FSMContext, uid: int, value: str):
    data = await state.get_data()
    if error := check_content(data["new_type"], value):
        return await show(event, error, back_btn(f"rec:{data['rid']}"))
    await state.update_data(content=value)
    if data["new_type"] == "MX":
        await state.set_state(EditForm.retype_priority)
        return await show(event, "اولویت (Priority) را بفرستید، مثلاً <code>10</code>:",
                          back_btn(f"rec:{data['rid']}"))
    await retype_finish(event, state, uid)


async def retype_finish(event, state: FSMContext, uid: int, priority: int | None = None):
    data = await state.get_data()
    await state.clear()
    old, new_type = data["old"], data["new_type"]
    payload = {
        "type": new_type,
        "name": old["name"],
        "content": data["content"],
        "ttl": old["ttl"],
        "proxied": bool(old.get("proxied")) and new_type in PROXIABLE,
        "comment": old.get("comment") or "",
        "tags": old.get("tags") or [],
    }
    if priority is not None:
        payload["priority"] = priority
    await save_record(event, uid, data["zid"], data["rid"], "PUT", payload)


@dp.callback_query(EditForm.retype_content, F.data == "keep")
async def retype_keep(cb: CallbackQuery, state: FSMContext):
    old = (await state.get_data())["old"]
    await retype_content(cb, state, cb.from_user.id, old.get("content", ""))


@dp.message(EditForm.retype_content, F.text)
async def retype_value(m: Message, state: FSMContext):
    await retype_content(m, state, m.from_user.id, m.text.strip())


@dp.message(EditForm.retype_priority, F.text)
async def retype_priority(m: Message, state: FSMContext):
    priority = parse_priority(m.text.strip())
    if priority is None:
        return await m.answer("عددی بین 0 تا 65535 بفرستید.")
    await retype_finish(m, state, m.from_user.id, priority)


# ---------- حذف ----------
@dp.callback_query(F.data.startswith("del:"))
async def delete_ask(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rid = cb.data.split(":")[1]
    r = await get_record(cb.from_user.id, rid)
    await show(cb, f"⚠️ <b>این رکورد حذف شود؟</b>\n{r['type']} <code>{esc(r['name'])}</code>", keyboard(
        [(f"{icon('CONFIRM')} بله، حذف کن", f"delok:{rid}"), (f"{icon('CANCEL')} خیر", f"rec:{rid}")]
    ))


@dp.callback_query(F.data.startswith("delok:"))
async def delete_record(cb: CallbackQuery):
    uid = cb.from_user.id
    zid, _ = zone_of(uid)
    await cf_call(token_of(uid), "DELETE", f"/zones/{zid}/dns_records/{cb.data.split(':')[1]}")
    await show(cb, f"{icon('DELETE')} رکورد حذف شد.",
               keyboard([(f"{icon('BACK')} بازگشت به لیست", "records")]))


# ==================== خطاها و پیام‌های دیگر ====================
@dp.callback_query()
async def stale_button(cb: CallbackQuery):
    await cb.answer("این دکمه منقضی شده است. /start را بزنید.", show_alert=True)


@dp.message()
async def fallback(m: Message):
    await m.answer("متوجه نشدم. یک پیام متنی مناسب بفرستید یا /start بزنید.")


@dp.errors()
async def on_error(event: ErrorEvent):
    if isinstance(event.exception, CFError):
        text = f"{icon('ERROR')} خطا: {esc(short(str(event.exception), 1000))}"
    else:
        logging.exception("unhandled error", exc_info=event.exception)
        text = f"{icon('ERROR')} خطای غیرمنتظره رخ داد. جزئیات در لاگ ربات ثبت شد."
    update = event.update
    message = update.message or (update.callback_query and update.callback_query.message)
    if message:
        await message.answer(text, reply_markup=back_btn())


# ==================== Main ====================
async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await bot.delete_webhook(drop_pending_updates=True)
    print("🟢 Bot is running...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
