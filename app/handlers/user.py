from __future__ import annotations

import asyncio
import logging
from html import escape

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    FSInputFile,
    InputMediaPhoto,
    Message,
)

from app import db, keyboards
from app.downloader import (
    DownloadError,
    DownloadResult,
    download_video,
    extract_audio,
    extract_url,
    is_supported_url,
)
from app.handlers.ui import drop_ui, replace_ui, safe_delete, send_temp
from app.subscriptions import missing_channels

router = Router()
log = logging.getLogger(__name__)
busy_users: set[int] = set()
busy_lock = asyncio.Lock()
active_tasks: dict[int, asyncio.Task] = {}


def _start_text(name: str) -> str:
    return (
        f"👋 <b>Привет, {name}!</b>\n\n"
        "Я скачиваю видео из <b>TikTok</b> и <b>YouTube</b> без водяного знака.\n\n"
        "📥 <b>Как пользоваться:</b> просто пришли мне ссылку — и получи видео.\n\n"
        "🎬 TikTok — видео, слайдшоу и звук\n"
        "▶️ YouTube — ролики и Shorts\n\n"
        "Подробности — по кнопке «❓ Помощь»."
    )


HELP_TEXT = (
    "ℹ️ <b>Помощь</b>\n\n"
    "Просто пришли ссылку на видео — я скачаю и отправлю его файлом.\n\n"
    "<b>Поддерживается:</b>\n"
    "• 🎬 TikTok — видео и слайдшоу (слайдшоу прихожу фотографиями)\n"
    "• ▶️ YouTube — ролики и Shorts\n"
    "• 🎵 После видео пришлю его звук отдельным аудиофайлом\n\n"
    "<b>Стоит знать:</b>\n"
    "• Видео приходят без водяного знака\n"
    "• Пока идёт скачивание, новое не принять — но его можно отменить кнопкой «❌ Отменить загрузку»\n"
    "• Приватные, удалённые и 18+ видео скачать не получится\n\n"
    "Пришли ссылку и получи видео 👇"
)

BUSY_TEXT = (
    "⏳ Подожди, предыдущее видео ещё качается.\n"
    "Его можно отменить кнопкой «❌ Отменить загрузку»."
)

DOWNLOAD_STATUS_TEXT = "⏳ Скачиваю видео, это займёт до минуты…"


async def require_subscriptions(message: Message) -> bool:
    user = message.from_user
    if user is None:
        return False
    missing = await missing_channels(message.bot, user.id)
    if not missing:
        return True
    await replace_ui(
        user.id,
        message,
        "🔒 Чтобы пользоваться ботом, подпишись на каналы ниже и нажми «✅ Я подписался».",
        reply_markup=keyboards.subscribe_keyboard(missing),
    )
    return False


def _is_group_chat(message: Message) -> bool:
    return message.chat.type in {"group", "supergroup"}


async def _save_chat(message: Message) -> None:
    if _is_group_chat(message):
        await db.upsert_group(message.chat.id, message.chat.title)
    elif message.from_user:
        await db.upsert_user(message.from_user.id, message.from_user.username, message.from_user.full_name)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    user = message.from_user
    if user is None:
        return
    await _save_chat(message)
    bot_info = await message.bot.get_me()
    await replace_ui(
        user.id,
        message,
        _start_text(escape(user.full_name or "друг")),
        reply_markup=keyboards.main_menu(user.id),
    )
    await send_temp(
        message,
        "➕ Хочешь добавить бота в группу? Жми кнопку:",
        seconds=600,
        reply_markup=keyboards.add_to_group_keyboard(bot_info.username),
    )


@router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    user = message.from_user
    if user is None:
        return
    await message.answer(f"🆔 Твой Telegram ID: <code>{user.id}</code>")


@router.message(Command("help"))
@router.message(F.text == "❓ Помощь")
async def help_button(message: Message) -> None:
    if not await require_subscriptions(message):
        return
    if message.from_user is None:
        return
    await replace_ui(message.from_user.id, message, HELP_TEXT)


@router.callback_query(F.data == "check_subs")
async def check_subs(callback: CallbackQuery) -> None:
    user = callback.from_user
    if callback.message is None:
        return
    missing = await missing_channels(callback.bot, user.id)
    if missing:
        await callback.answer("Подписки ещё нет на все каналы.", show_alert=True)
        await callback.message.edit_text(
            "🔒 Чтобы пользоваться ботом, подпишись на каналы ниже и нажми «✅ Я подписался».",
            reply_markup=keyboards.subscribe_keyboard(missing),
        )
        return
    await callback.answer("Готово!")
    drop_ui(user.id)
    await callback.message.edit_text(
        "✅ <b>Подписки подтверждены!</b>\n\n"
        "Теперь просто пришли ссылку на видео 🎬"
    )


@router.my_chat_member()
async def my_chat_member(update: ChatMemberUpdated) -> None:
    chat = update.chat
    if chat.type not in {"group", "supergroup"}:
        return
    status = update.new_chat_member.status
    if status in {"member", "administrator"}:
        await db.upsert_group(chat.id, chat.title)
    elif status in {"left", "kicked"}:
        await db.remove_broadcast_chat(chat.id)


async def _edit_status(status: Message, text: str) -> None:
    try:
        await status.edit_text(text, reply_markup=None)
    except Exception:
        pass


async def _send_result(message: Message, status: Message, result: DownloadResult) -> None:
    bot_username = (await message.bot.get_me()).username
    credit_line = f"\n\n📥 Скачано через: @{bot_username}"
    if result.kind == "photos" and result.photos:
        for index in range(0, len(result.photos), 10):
            chunk = result.photos[index:index + 10]
            media = [InputMediaPhoto(media=FSInputFile(photo)) for photo in chunk]
            if index == 0:
                media[0].caption = (
                    f"🖼 {result.source} — {escape(result.title)}{credit_line}"
                )
            await message.answer_media_group(media=media)
    elif result.kind == "video" and result.path:
        caption = f"🎬 {result.source} — {escape(result.title)}{credit_line}"
        filename = f"{result.source}.mp4"
        try:
            await message.answer_video(
                video=FSInputFile(result.path, filename=filename),
                caption=caption,
                supports_streaming=True,
            )
        except Exception:
            await message.answer_document(
                document=FSInputFile(result.path, filename=filename),
                caption=caption,
            )
        audio = None
        try:
            audio = await extract_audio(result.path)
        except Exception:
            audio = None
        if audio is not None:
            try:
                await message.answer_audio(
                    audio=FSInputFile(audio, filename="sound.mp3"),
                    title=result.title[:64],
                    performer=result.source,
                    caption="🎵 Звук из видео",
                )
            except Exception:
                log.exception("Failed to send audio for url")
            finally:
                audio.unlink(missing_ok=True)
    else:
        raise DownloadError("Не удалось получить контент по ссылке.")
    await safe_delete(status)


async def _process_download(message: Message, status: Message, url: str) -> None:
    try:
        result = await download_video(url)
        try:
            await _send_result(message, status, result)
        finally:
            result.cleanup()
    except asyncio.CancelledError:
        raise
    except DownloadError as exc:
        await _edit_status(status, f"⚠️ {exc}")
    except Exception:
        log.exception("Failed to process url %s", url)
        await _edit_status(status, "⚠️ Не получилось отправить контент. Попробуй другую ссылку.")


@router.callback_query(F.data == "dl:cancel")
async def cancel_download(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    task = active_tasks.get(user_id)
    if task is None or task.done():
        await callback.answer("Активной загрузки нет.")
        return
    task.cancel()
    await callback.answer("✅ Загрузка отменена")
    await safe_delete(callback.message)


@router.message(F.text)
async def handle_link(message: Message) -> None:
    user = message.from_user
    if user is None or not message.text:
        return
    if message.text.startswith("/") or message.text in {"❓ Помощь", "⚙️ Админ-панель"}:
        return

    await _save_chat(message)

    url = extract_url(message.text)
    if url is None:
        if not _is_group_chat(message):
            await send_temp(
                message,
                "📎 Пришли ссылку на видео из TikTok или YouTube.",
                seconds=15,
            )
        return
    if not await require_subscriptions(message):
        return
    if not is_supported_url(url):
        if not _is_group_chat(message):
            await send_temp(
                message,
                "⚠️ Пока умею скачивать только TikTok и YouTube.",
                seconds=15,
            )
        return

    async with busy_lock:
        if user.id in busy_users:
            await send_temp(message, BUSY_TEXT, seconds=15)
            return
        busy_users.add(user.id)

    status = await message.answer(
        DOWNLOAD_STATUS_TEXT,
        reply_markup=keyboards.cancel_download_keyboard(),
    )
    process_task = asyncio.create_task(_process_download(message, status, url))
    active_tasks[user.id] = process_task
    try:
        await process_task
    except asyncio.CancelledError:
        log.info("Download cancelled by user %s", user.id)
    finally:
        active_tasks.pop(user.id, None)
        async with busy_lock:
            busy_users.discard(user.id)
