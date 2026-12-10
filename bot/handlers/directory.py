from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramMigrateToChat
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.runtime import Services


async def directory(message: Message, services: Services) -> None:
    if message.from_user.id != await services.db.owner_id():
        await message.answer("Команда доступна владельцу бота.")
        return

    command, *args = message.text.lower().split()
    if args:
        if command == "!выход" and len(args) == 1 and args[0].isascii() and args[0].startswith("-") and args[0][1:].isdigit() and len(args[0]) <= 20:
            await message.answer(await leave(message.bot, services, int(args[0])))
        else:
            await message.answer("Команды: !Группы, !Выход или !Выход ID.")
        return

    # Older databases have IDs but no membership records or titles.
    for chat_id, title in await services.db.known_chats():
        if title is not None:
            continue
        try:
            member = await message.bot.get_chat_member(chat_id, message.bot.id)
            if member.status in {"left", "kicked"} or getattr(member, "is_member", True) is False:
                await services.db.forget_chat(chat_id)
                continue
            chat = await message.bot.get_chat(chat_id)
            await services.db.register_chat(chat_id, chat.title or str(chat_id))
        except TelegramMigrateToChat as exc:
            await services.db.migrate_group(chat_id, exc.migrate_to_chat_id)
        except TelegramForbiddenError:
            await services.db.forget_chat(chat_id)
        except TelegramAPIError:
            continue

    chats = await services.db.known_chats()
    if not chats:
        await message.answer("Список чатов пока пуст.")
        return
    for start in range(0, len(chats), 12):
        lines = [f"Чаты {start + 1}–{min(start + 12, len(chats))} из {len(chats)}"]
        buttons = []
        for number, (chat_id, title) in enumerate(chats[start:start + 12], start + 1):
            name = " ".join(title.split()) if title else "Участие пока не подтверждено"
            lines.append(f"{number}. {name} · {chat_id}")
            if command == "!выход":
                buttons.append([InlineKeyboardButton(text=f"Выйти из №{number}", callback_data=f"leave:{chat_id}")])
        await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None)


async def leave(bot, services: Services, chat_id: int) -> str:
    chats = dict(await services.db.known_chats())
    if chat_id not in chats:
        return "Этого чата уже нет в списке."
    try:
        await bot.leave_chat(chat_id)
    except TelegramAPIError:
        return "Telegram не подтвердил выход. Проверь список и повтори команду."
    await services.db.forget_chat(chat_id)
    return f"Вышел из чата «{chats[chat_id] or chat_id}» ({chat_id})."


async def leave_selected(query: CallbackQuery, services: Services) -> None:
    if not isinstance(query.message, Message) or query.message.chat.type != "private" or query.from_user.id != await services.db.owner_id():
        await query.answer("Только для владельца.", show_alert=True)
        return
    await query.answer()
    chat_id = int(query.data.split(":")[1])
    await query.message.answer(await leave(query.bot, services, chat_id))
