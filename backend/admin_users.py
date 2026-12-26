from html import escape
from time import monotonic
from uuid import uuid4

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from backend import beta, database as db
from backend.config import ADMIN_ID, test_registration_reset_allowed


PAGE_SIZE = 8
PROFILE_COLUMNS = ("telegram_id, COALESCE(telegram_username, username) AS telegram_username, "
                   "telegram_first_name, telegram_last_name")
# One active confirmation for the administrator, bound to its message.
pending_confirmation = None


def profile_name(user):
    return " ".join(filter(None, (user["telegram_first_name"], user["telegram_last_name"])))


def button(text, action):
    return InlineKeyboardButton(text=text, callback_data=f"admin_users:{action}")


async def render_page(page):
    async with db.get_db() as conn:
        async with conn.execute("SELECT COUNT(*) FROM users") as cursor:
            total = (await cursor.fetchone())[0]
        last = max(0, (total - 1) // PAGE_SIZE)
        page = min(page, last)
        async with conn.execute(
            f"SELECT {PROFILE_COLUMNS} FROM users ORDER BY id LIMIT ? OFFSET ?",
            (PAGE_SIZE, page * PAGE_SIZE),
        ) as cursor:
            users = await cursor.fetchall()
    rows = []
    for user in users:
        handle = f"@{user['telegram_username']}" if user["telegram_username"] else ""
        identity = " · ".join(filter(None, (profile_name(user)[:95], handle))) or "Нет данных"
        label = f"{identity} · {user['telegram_id']}"
        rows.append([button(label, f"card:{page}:{user['telegram_id']}")])
    navigation = []
    if page:
        navigation.append(button("←", f"page:{page - 1}"))
    if page < last:
        navigation.append(button("→", f"page:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton(text="← Назад", callback_data="admin_section:people")])
    title = f"<b>Список пользователей</b> · {page + 1}/{last + 1}" if total else "Пользователей пока нет."
    return title, rows


async def render_card(page, telegram_id, *, confirmation=None, notice=""):
    async with db.get_db() as conn, conn.execute(
        f"SELECT {PROFILE_COLUMNS} FROM users WHERE telegram_id=?", (telegram_id,),
    ) as cursor:
        user = await cursor.fetchone()
    if user is None:
        return await render_page(page)
    name = profile_name(user)
    text = f"Telegram ID: <code>{telegram_id}</code>"
    if name:
        text = f"<b>{escape(name)}</b>\n{text}"
    elif not user["telegram_username"]:
        text = f"<b>Нет данных</b>\n{text}"
    if user["telegram_username"]:
        text += f"\n@{escape(user['telegram_username'])}"
    if confirmation:
        text += "\n\nСбросить регистрацию для теста? Плейлисты сохранятся."
        return text, [
            [button("Подтвердить сброс", f"confirm:{confirmation}")],
            [button("Отмена", f"cancel:{confirmation}")],
        ]
    rows = [[button("← К списку", f"page:{page}")]]
    if test_registration_reset_allowed(telegram_id):
        rows.insert(0, [button("Сбросить регистрацию для теста", f"reset:{page}:{telegram_id}")])
    if notice:
        text += f"\n\n{notice}"
    return text, rows


async def handle(callback, edit_panel):
    global pending_confirmation
    message = callback.message
    if callback.from_user.id != ADMIN_ID or not isinstance(message, Message) or message.chat.type != "private":
        return await callback.answer("⛔ Нет прав", show_alert=True)
    _, action, *args = callback.data.split(":")
    if action in {"confirm", "cancel"}:
        pending = pending_confirmation
        if pending is None:
            return await callback.answer("Откройте карточку заново.", show_alert=True)
        token, message_id, page, telegram_id, expires_at = pending
        if args != [token] or message.message_id != message_id or monotonic() >= expires_at:
            return await callback.answer("Откройте карточку заново.", show_alert=True)
        pending_confirmation = None
        notice = "Сброс отменён."
        if action == "confirm":
            if not await beta.reset_test_admission(telegram_id):
                return await callback.answer("Сброс для этого аккаунта запрещён.", show_alert=True)
            notice = "Регистрация сброшена. Отправьте /start с тестового аккаунта."
        text, rows = await render_card(page, telegram_id, notice=notice)
    elif action == "page" and len(args) == 1 and args[0].isascii() and args[0].isdecimal():
        text, rows = await render_page(int(args[0]))
    elif action in {"card", "reset"} and len(args) == 2 and all(
        value.isascii() and value.isdecimal() and len(value) <= 16 for value in args
    ):
        page, telegram_id = map(int, args)
        token = None
        if action == "reset":
            if not test_registration_reset_allowed(telegram_id):
                return await callback.answer("Сброс для этого аккаунта запрещён.", show_alert=True)
            token = uuid4().hex
            pending_confirmation = (token, message.message_id, page, telegram_id, monotonic() + 300)
        text, rows = await render_card(page, telegram_id, confirmation=token)
    else:
        return await callback.answer("Кнопка устарела.", show_alert=True)
    await callback.answer()
    await edit_panel(message, text, InlineKeyboardMarkup(inline_keyboard=rows))
