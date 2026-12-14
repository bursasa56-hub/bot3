from __future__ import annotations

import asyncio
import logging

from aiogram.types import Message

log = logging.getLogger(__name__)

_last_ui: dict[int, Message] = {}


async def safe_delete(message: Message | None) -> None:
    if message is None:
        return
    try:
        await message.delete()
    except Exception:
        pass


async def replace_ui(user_id: int, anchor: Message, text: str, reply_markup=None) -> Message:
    old = _last_ui.pop(user_id, None)
    await safe_delete(old)
    msg = await anchor.answer(text, reply_markup=reply_markup)
    _last_ui[user_id] = msg
    return msg


async def send_temp(anchor: Message, text: str, seconds: int = 15, reply_markup=None) -> Message:
    msg = await anchor.answer(text, reply_markup=reply_markup)

    async def _cleanup() -> None:
        await asyncio.sleep(seconds)
        await safe_delete(msg)

    asyncio.create_task(_cleanup())
    return msg


def drop_ui(user_id: int) -> None:
    _last_ui.pop(user_id, None)
