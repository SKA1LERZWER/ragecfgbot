"""Telegram-бот: магазин цифровых товаров.

После оплаты бот автоматически отправляет покупателю файлы/тексты,
которые администратор прикрепил к товару.
"""
import asyncio
import html
import logging
import os
from datetime import datetime

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
# Оплата только Telegram Stars (валюта XTR, провайдер не нужен)
CURRENCY = "XTR"
PROTECT_CONTENT = os.getenv("PROTECT_CONTENT", "0") == "1"
DB_PATH = os.getenv("DB_PATH", "shop.db")
SHOP_NAME = os.getenv("SHOP_NAME", "Магазин цифровых товаров")

router = Router()
admin_router = Router()
admin_router.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin_router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))


# ----------------------------------------------------------------- БД
async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS products(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                price INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS product_files(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                kind TEXT NOT NULL,          -- document/photo/video/audio/text
                content TEXT NOT NULL,       -- file_id или текст
                caption TEXT
            );
            CREATE TABLE IF NOT EXISTS orders(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                product_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                currency TEXT NOT NULL,
                charge_id TEXT UNIQUE,
                created_at TEXT NOT NULL
            );
            """
        )
        await db.commit()


async def fetch_all(sql: str, args: tuple = ()) -> list[aiosqlite.Row]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, args) as cur:
            return await cur.fetchall()


async def fetch_one(sql: str, args: tuple = ()):
    rows = await fetch_all(sql, args)
    return rows[0] if rows else None


async def execute(sql: str, args: tuple = ()) -> aiosqlite.Cursor:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(sql, args)
        await db.commit()
        return cur


# ------------------------------------------------------------ Утилиты
def fmt_price(price: int) -> str:
    return "Бесплатно" if price == 0 else f"⭐ {price}"


async def send_content(bot: Bot, chat_id: int, product_id: int) -> None:
    files = await fetch_all(
        "SELECT kind, content, caption FROM product_files WHERE product_id=? ORDER BY id",
        (product_id,),
    )
    for f in files:
        kind, content, caption = f["kind"], f["content"], f["caption"]
        try:
            if kind == "text":
                await bot.send_message(chat_id, content, protect_content=PROTECT_CONTENT)
            elif kind == "document":
                await bot.send_document(chat_id, content, caption=caption, protect_content=PROTECT_CONTENT)
            elif kind == "photo":
                await bot.send_photo(chat_id, content, caption=caption, protect_content=PROTECT_CONTENT)
            elif kind == "video":
                await bot.send_video(chat_id, content, caption=caption, protect_content=PROTECT_CONTENT)
            elif kind == "audio":
                await bot.send_audio(chat_id, content, caption=caption, protect_content=PROTECT_CONTENT)
        except Exception:
            logging.exception("Не удалось отправить файл %s пользователю %s", content, chat_id)
            await bot.send_message(chat_id, "⚠️ Не удалось отправить один из файлов. "
                                            "Попробуйте позже через «Мои покупки» или напишите в поддержку.")


# --------------------------------------------------------- Покупатель
def main_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="🛍 Каталог", callback_data="catalog")
    kb.button(text="📦 Мои покупки", callback_data="my")
    kb.adjust(1)
    return kb.as_markup()


def back_menu_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ В меню", callback_data="menu")
    return kb.as_markup()


def welcome_text() -> str:
    return (f"👋 Добро пожаловать в <b>{html.escape(SHOP_NAME)}</b>!\n\n"
            "Выберите товар в каталоге. После оплаты файлы придут сюда автоматически.")


@router.message(CommandStart())
async def start(m: Message):
    await m.answer(welcome_text(), reply_markup=main_menu())


@router.callback_query(F.data == "menu")
async def to_menu(c: CallbackQuery):
    await c.message.answer(welcome_text(), reply_markup=main_menu())
    await c.answer()


@router.callback_query(F.data == "catalog")
async def catalog(c: CallbackQuery):
    products = await fetch_all(
        "SELECT p.id, p.title, p.price FROM products p WHERE p.active=1 "
        "AND EXISTS(SELECT 1 FROM product_files f WHERE f.product_id=p.id) ORDER BY p.id"
    )
    if not products:
        await c.message.answer("Каталог пока пуст.", reply_markup=back_menu_kb())
        return await c.answer()
    kb = InlineKeyboardBuilder()
    for p in products:
        kb.button(text=f"{p['title']} — {fmt_price(p['price'])}", callback_data=f"item:{p['id']}")
    kb.button(text="⬅️ В меню", callback_data="menu")
    kb.adjust(1)
    await c.message.answer("🛍 <b>Каталог</b>", reply_markup=kb.as_markup())
    await c.answer()


@router.callback_query(F.data.startswith("item:"))
async def item(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    p = await fetch_one("SELECT * FROM products WHERE id=? AND active=1", (pid,))
    if not p:
        return await c.answer("Товар недоступен", show_alert=True)
    kb = InlineKeyboardBuilder()
    if p["price"] == 0:
        kb.button(text="🎁 Получить бесплатно", callback_data=f"free:{pid}")
    else:
        kb.button(text=f"💳 Купить за {fmt_price(p['price'])}", callback_data=f"buy:{pid}")
    kb.button(text="⬅️ В каталог", callback_data="catalog")
    kb.adjust(1)
    await c.message.answer(f"<b>{html.escape(p['title'])}</b>\n\n{html.escape(p['description'])}\n\n"
                           f"Цена: <b>{fmt_price(p['price'])}</b>", reply_markup=kb.as_markup())
    await c.answer()


@router.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery, bot: Bot):
    pid = int(c.data.split(":")[1])
    p = await fetch_one("SELECT * FROM products WHERE id=? AND active=1", (pid,))
    if not p:
        return await c.answer("Товар недоступен", show_alert=True)
    if p["price"] <= 0:
        return await c.answer("Этот товар бесплатный", show_alert=True)
    await bot.send_invoice(
        chat_id=c.from_user.id,
        title=p["title"][:32],
        description=(p["description"] or p["title"])[:255],
        payload=f"buy:{pid}",
        provider_token="",
        currency=CURRENCY,
        prices=[LabeledPrice(label=p["title"][:32], amount=p["price"])],
    )
    await c.answer()


@router.callback_query(F.data.startswith("free:"))
async def free_item(c: CallbackQuery, bot: Bot):
    pid = int(c.data.split(":")[1])
    p = await fetch_one("SELECT * FROM products WHERE id=? AND active=1", (pid,))
    if not p or p["price"] != 0:
        return await c.answer("Товар недоступен", show_alert=True)
    await execute(
        "INSERT OR IGNORE INTO orders(user_id, username, product_id, amount, currency, charge_id, created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (c.from_user.id, c.from_user.username, pid, 0, CURRENCY,
         f"free:{c.from_user.id}:{pid}", datetime.now().isoformat(timespec="seconds")),
    )
    await c.answer()
    await c.message.answer("🎁 Отправляю ваш товар…")
    await send_content(bot, c.from_user.id, pid)


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    try:
        pid = int(q.invoice_payload.split(":")[1])
    except (IndexError, ValueError):
        return await q.answer(ok=False, error_message="Некорректный заказ")
    p = await fetch_one("SELECT * FROM products WHERE id=? AND active=1", (pid,))
    if not p:
        return await q.answer(ok=False, error_message="Товар больше недоступен")
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def paid(m: Message, bot: Bot):
    sp = m.successful_payment
    pid = int(sp.invoice_payload.split(":")[1])
    amount = sp.total_amount
    cur = await execute(
        "INSERT OR IGNORE INTO orders(user_id, username, product_id, amount, currency, charge_id, created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (m.from_user.id, m.from_user.username, pid, amount, sp.currency,
         sp.telegram_payment_charge_id, datetime.now().isoformat(timespec="seconds")),
    )
    if cur.rowcount == 0:  # повторное уведомление
        return
    p = await fetch_one("SELECT title FROM products WHERE id=?", (pid,))
    await m.answer("✅ Оплата прошла успешно! Отправляю ваш товар…")
    await send_content(bot, m.from_user.id, pid)
    for admin in ADMIN_IDS:
        try:
            who = f"@{m.from_user.username}" if m.from_user.username else m.from_user.id
            await bot.send_message(admin, f"💰 Новая покупка: {html.escape(p['title'])} — "
                                          f"{fmt_price(amount)} ({who})")
        except Exception:
            pass


@router.callback_query(F.data == "my")
async def my_purchases(c: CallbackQuery):
    rows = await fetch_all(
        "SELECT DISTINCT p.id, p.title FROM orders o JOIN products p ON p.id=o.product_id "
        "WHERE o.user_id=? ORDER BY o.id DESC", (c.from_user.id,))
    if not rows:
        await c.message.answer("У вас пока нет покупок.", reply_markup=back_menu_kb())
        return await c.answer()
    kb = InlineKeyboardBuilder()
    for r in rows:
        kb.button(text=f"📥 {r['title']}", callback_data=f"resend:{r['id']}")
    kb.button(text="⬅️ В меню", callback_data="menu")
    kb.adjust(1)
    await c.message.answer("📦 <b>Ваши покупки</b> (нажмите, чтобы получить файлы снова):",
                           reply_markup=kb.as_markup())
    await c.answer()


@router.callback_query(F.data.startswith("resend:"))
async def resend(c: CallbackQuery, bot: Bot):
    pid = int(c.data.split(":")[1])
    bought = await fetch_one("SELECT 1 FROM orders WHERE user_id=? AND product_id=?", (c.from_user.id, pid))
    if not bought:
        return await c.answer("Покупка не найдена", show_alert=True)
    await send_content(bot, c.from_user.id, pid)
    await c.answer()


# ------------------------------------------------------------ Админка
class AddProduct(StatesGroup):
    title = State()
    description = State()
    price = State()
    files = State()


class EditProduct(StatesGroup):
    value = State()


@admin_router.message(Command("admin"))
async def admin_help(m: Message):
    await m.answer(
        "🔧 <b>Админ-панель</b>\n\n"
        "/add — добавить товар\n"
        "/products — список товаров (скрыть/показать/удалить)\n"
        "/sales — статистика продаж\n"
        "/cancel — отменить текущее действие"
    )


@admin_router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.")


@admin_router.message(Command("add"))
async def add_start(m: Message, state: FSMContext):
    await state.set_state(AddProduct.title)
    await m.answer("Введите <b>название</b> товара:")


@admin_router.message(AddProduct.title, F.text)
async def add_title(m: Message, state: FSMContext):
    await state.update_data(title=m.text.strip())
    await state.set_state(AddProduct.description)
    await m.answer("Введите <b>описание</b> (или «-», чтобы пропустить):")


@admin_router.message(AddProduct.description, F.text)
async def add_desc(m: Message, state: FSMContext):
    desc = "" if m.text.strip() == "-" else m.text.strip()
    await state.update_data(description=desc)
    await state.set_state(AddProduct.price)
    await m.answer("Введите <b>цену</b> целым числом в звёздах ⭐.\n"
                   "<b>0</b> — бесплатный товар (удобно, чтобы проверить выдачу файлов):")


@admin_router.message(AddProduct.price, F.text)
async def add_price(m: Message, state: FSMContext):
    if not m.text.strip().isdigit():
        return await m.answer("Нужно целое число (0 — бесплатно). Попробуйте ещё раз:")
    await state.update_data(price=int(m.text), files=[])
    await state.set_state(AddProduct.files)
    await m.answer("Теперь отправляйте то, что получит покупатель: <b>файлы, фото, видео, аудио</b> "
                   "или <b>текст</b> (ключ, ссылка, инструкция). Можно несколько сообщений.\n"
                   "Когда закончите — /done")


async def _push_file(m: Message, state: FSMContext, kind: str, content: str, caption: str | None):
    data = await state.get_data()
    files = data.get("files", [])
    files.append({"kind": kind, "content": content, "caption": caption})
    await state.update_data(files=files)
    await m.answer(f"➕ Добавлено ({len(files)}). Ещё что-то или /done")


@admin_router.message(AddProduct.files, Command("done"))
async def add_done(m: Message, state: FSMContext):
    data = await state.get_data()
    if not data.get("files"):
        return await m.answer("Вы ещё ничего не добавили. Отправьте файл или текст.")
    if data.get("edit_id"):  # режим замены файлов существующего товара
        pid = data["edit_id"]
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM product_files WHERE product_id=?", (pid,))
            await db.executemany(
                "INSERT INTO product_files(product_id, kind, content, caption) VALUES(?,?,?,?)",
                [(pid, f["kind"], f["content"], f["caption"]) for f in data["files"]])
            await db.commit()
        await state.clear()
        return await m.answer(f"✅ Файлы товара #{pid} заменены, всего: {len(data['files'])}.")
    cur = await execute("INSERT INTO products(title, description, price) VALUES(?,?,?)",
                        (data["title"], data["description"], data["price"]))
    pid = cur.lastrowid
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executemany(
            "INSERT INTO product_files(product_id, kind, content, caption) VALUES(?,?,?,?)",
            [(pid, f["kind"], f["content"], f["caption"]) for f in data["files"]])
        await db.commit()
    await state.clear()
    await m.answer(f"✅ Товар «{html.escape(data['title'])}» добавлен (ID {pid}), "
                   f"файлов: {len(data['files'])}.")


@admin_router.message(AddProduct.files, F.document)
async def add_doc(m: Message, state: FSMContext):
    await _push_file(m, state, "document", m.document.file_id, m.caption)


@admin_router.message(AddProduct.files, F.photo)
async def add_photo(m: Message, state: FSMContext):
    await _push_file(m, state, "photo", m.photo[-1].file_id, m.caption)


@admin_router.message(AddProduct.files, F.video)
async def add_video(m: Message, state: FSMContext):
    await _push_file(m, state, "video", m.video.file_id, m.caption)


@admin_router.message(AddProduct.files, F.audio)
async def add_audio(m: Message, state: FSMContext):
    await _push_file(m, state, "audio", m.audio.file_id, m.caption)


@admin_router.message(AddProduct.files, F.text, ~F.text.startswith("/"))
async def add_text(m: Message, state: FSMContext):
    await _push_file(m, state, "text", m.text, None)


@admin_router.message(Command("products"))
async def products_list(m: Message):
    rows = await fetch_all("SELECT * FROM products ORDER BY id")
    if not rows:
        return await m.answer("Товаров нет. Добавьте через /add")
    for p in rows:
        n = (await fetch_one("SELECT COUNT(*) c FROM product_files WHERE product_id=?", (p["id"],)))["c"]
        kb = InlineKeyboardBuilder()
        kb.button(text="🙈 Скрыть" if p["active"] else "👁 Показать", callback_data=f"adm_toggle:{p['id']}")
        kb.button(text="📤 Тест выдачи", callback_data=f"adm_test:{p['id']}")
        kb.button(text="✏️ Изменить", callback_data=f"adm_edit:{p['id']}")
        kb.button(text="🗑 Удалить", callback_data=f"adm_del:{p['id']}")
        kb.adjust(2)
        await m.answer(f"<b>#{p['id']} {html.escape(p['title'])}</b> — {fmt_price(p['price'])}\n"
                       f"Файлов: {n} | {'🟢 активен' if p['active'] else '⚪️ скрыт'}",
                       reply_markup=kb.as_markup())


@admin_router.callback_query(F.data.startswith("adm_test:"))
async def adm_test(c: CallbackQuery, bot: Bot):
    pid = int(c.data.split(":")[1])
    await c.answer("Отправляю…")
    await send_content(bot, c.from_user.id, pid)


@admin_router.callback_query(F.data.startswith("adm_edit:"))
async def adm_edit(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    kb = InlineKeyboardBuilder()
    kb.button(text="Название", callback_data=f"edf:title:{pid}")
    kb.button(text="Описание", callback_data=f"edf:description:{pid}")
    kb.button(text="Цена", callback_data=f"edf:price:{pid}")
    kb.button(text="Файлы (заменить)", callback_data=f"edf:files:{pid}")
    kb.adjust(2)
    await c.message.answer(f"Что изменить в товаре #{pid}?", reply_markup=kb.as_markup())
    await c.answer()


@admin_router.callback_query(F.data.startswith("edf:"))
async def edit_field(c: CallbackQuery, state: FSMContext):
    _, field, pid = c.data.split(":")
    pid = int(pid)
    if not await fetch_one("SELECT 1 FROM products WHERE id=?", (pid,)):
        return await c.answer("Товар не найден", show_alert=True)
    if field == "files":
        await state.set_state(AddProduct.files)
        await state.update_data(edit_id=pid, files=[])
        await c.message.answer("Отправьте <b>новые</b> файлы/текст — они полностью заменят старые. "
                               "Когда закончите — /done (отмена — /cancel).")
    else:
        await state.set_state(EditProduct.value)
        await state.update_data(field=field, pid=pid)
        hint = {"title": "новое название", "description": "новое описание (или «-» чтобы очистить)",
                "price": "новую цену в звёздах ⭐ (целое число)"}[field]
        await c.message.answer(f"Введите {hint}:")
    await c.answer()


@admin_router.message(EditProduct.value, F.text, ~F.text.startswith("/"))
async def edit_value(m: Message, state: FSMContext):
    data = await state.get_data()
    field, pid, text = data["field"], data["pid"], m.text.strip()
    if field == "price":
        if not text.isdigit():
            return await m.answer("Нужно целое число (0 — бесплатно). Попробуйте ещё раз:")
        value = int(text)
    elif field == "description":
        value = "" if text == "-" else text
    else:
        value = text
    # field берётся только из фиксированного набора выше (title/description/price)
    await execute(f"UPDATE products SET {field}=? WHERE id=?", (value, pid))
    await state.clear()
    await m.answer(f"✅ Товар #{pid} обновлён. Проверьте в /products")


@admin_router.callback_query(F.data.startswith("adm_toggle:"))
async def adm_toggle(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    await execute("UPDATE products SET active = 1 - active WHERE id=?", (pid,))
    await c.answer("Готово")


@admin_router.callback_query(F.data.startswith("adm_del:"))
async def adm_del(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    await execute("DELETE FROM product_files WHERE product_id=?", (pid,))
    await execute("DELETE FROM products WHERE id=?", (pid,))
    await c.message.edit_text(f"🗑 Товар #{pid} удалён.")
    await c.answer()


@admin_router.message(Command("sales"))
async def sales(m: Message):
    rows = await fetch_all(
        "SELECT p.title, COUNT(*) cnt, SUM(o.amount) total, o.currency "
        "FROM orders o JOIN products p ON p.id=o.product_id GROUP BY o.product_id, o.currency")
    if not rows:
        return await m.answer("Продаж пока нет.")
    text = "📊 <b>Продажи</b>\n\n" + "\n".join(
        f"{html.escape(r['title'])}: {r['cnt']} шт. — {r['total']} {r['currency']}" for r in rows)
    await m.answer(text)


# -------------------------------------------------------------- Запуск
async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("Укажите BOT_TOKEN в файле .env")
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin_router)  # админка первой
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
