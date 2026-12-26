"""Telegram channel membership checks for the bot and Mini App."""

import asyncio
import logging
import os
from collections import OrderedDict
from time import monotonic

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError


CHANNEL_REQUIRED = "Подпишитесь на канал FreeDom Music, чтобы продолжить."
CHANNEL_UNAVAILABLE = "Не удалось проверить подписку. Попробуйте ещё раз через несколько секунд."


def required_channel():
    return os.getenv("BOT_REQUIRED_CHANNEL", "").strip()


def channel_url(channel):
    return f"https://t.me/{channel.lstrip('@')}"


channel_membership_cache = OrderedDict()
channel_checks = asyncio.Semaphore(12)


async def has_required_channel_membership(client: Bot, channel: str, user_id: int, *, refresh=False):
    key = (channel, user_id)
    if not refresh and channel_membership_cache.get(key, 0) > monotonic():
        return True
    async with channel_checks:
        if not refresh and channel_membership_cache.get(key, 0) > monotonic():
            return True
        channel_membership_cache.pop(key, None)
        try:
            member = await client.get_chat_member(chat_id=channel, user_id=user_id, request_timeout=5)
        except (TelegramAPIError, TimeoutError) as error:
            logging.getLogger(__name__).warning("Проверка подписки недоступна (%s)", type(error).__name__)
            return None
        allowed = member.status in {"creator", "administrator", "member"} or (
            member.status == "restricted" and member.is_member
        )
        if allowed:
            channel_membership_cache[key] = monotonic() + 15
            if len(channel_membership_cache) > 2048:
                channel_membership_cache.popitem(last=False)
        return allowed


